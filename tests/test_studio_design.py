from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core import db
from src.core.app import create_app
from src.core.repositories.access_tokens import AccessTokensRepository
from src.core.services import assistant_model, hosting, storefront_catalog, studio_design, studio_release as licenses

from test_saas_connector_ownership import owners
from test_seller_memberships import seller_shops


ROOT = "/internal/v1/seller/shops/{}/studio-design"
PUBLIC = "/api/v1/meta/appearance"
CLOCK = datetime(2026, 12, 22, 5, tzinfo=timezone.utc)


@pytest.fixture
def studio(owners, monkeypatch, tmp_path):
    shops, accounts, _ = owners
    first, second = shops
    product_ids = [f"studio-{uuid4().hex}" for _ in shops]
    hosts = [f"{shop}.example.test" for shop in shops]
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps(dict(zip(hosts, shops))))
    monkeypatch.setenv("STUDIO_DESIGN_ENABLED", "1")
    monkeypatch.setenv("STUDIO_RELEASE_ENABLED", "1")
    monkeypatch.setenv("STUDIO_RELEASE_SERVICE_ID", "studio-fixture")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = tmp_path / "issuer.pem"
    public.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    monkeypatch.setenv("STUDIO_RELEASE_PUBLIC_KEY_FILE", str(public))
    pin = {
        "release_id": 321, "asset_id": 32, "version": "2.4.0", "sha256": "a" * 64,
        "size": 64, "commit_sha": "1" * 40, "name": "studio-pro-2.4.0.tgz",
        **dict.fromkeys(("published_at", "asset_created_at", "available_at", "verified_at"), licenses.wire.stamp(CLOCK)),
    }
    pins = tmp_path / "pins.json"
    pins.write_text(json.dumps({"publisher_id": "verified-studio", "current_version": "2.4.0", "releases": [pin]}))
    monkeypatch.setenv("STUDIO_RELEASE_PINS_FILE", str(pins))
    clock = SimpleNamespace(now=CLOCK + timedelta(seconds=10))
    monkeypatch.setattr(licenses.wire, "now", lambda: clock.now)
    with db.session_scope(tenant_id=first) as session:
        role = session.scalar(text("SELECT current_user"))
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON storefront_studio_drafts, "
                             f"storefront_studio_assignments, storefront_studio_decisions, storefront_studio_designs TO {role}")
        conn.exec_driver_sql(f"GRANT SELECT ON products, hosting_invoices, tenant_hosting_plans TO {role}")
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE ON seller_agent_access, seller_mcp_grants, "
                             f"seller_sync_retries TO {role}")
        for shop, product in zip(shops, product_ids):
            conn.execute(text("""
                INSERT INTO products (tenant_id, id, external_id, title, images)
                VALUES (:tenant, :id, :id, 'Example product', CAST(:images AS json))
            """), {"tenant": shop, "id": product, "images": json.dumps([
                "https://external.example.test/image.png?fixture=secret",
                f"https://{shop}.example.test/media/tenants/{shop.encode().hex()}/example.webp",
            ])})
    with TestClient(create_app()) as client:
        yield SimpleNamespace(
            client=client, shops=shops, hosts=hosts, accounts=accounts, product_ids=product_ids, pin=pin, key=key, clock=clock,
        )
    with db._engine.begin() as conn:
        for shop in shops:
            for table in ("storefront_studio_designs", "storefront_studio_decisions", "storefront_studio_assignments",
                          "storefront_studio_drafts", "storefront_appearance_templates", "storefront_appearance",
                          "storefront_appearance_publications", "products", "seller_sync_retries"):
                conn.execute(text(f"DELETE FROM {table} WHERE tenant_id=:tenant"), {"tenant": shop})


def owner_headers(data, name="owner_a"):
    return data.accounts[name][2]


def draft(data, shop, document, expected=None, headers=None):
    response = data.client.put(ROOT.format(shop) + "/draft", headers=headers or owner_headers(data),
                               json={"expected_draft_version": expected, "design": document})
    return response


def publication(data, shop, draft_version, expected=None, *, status=200, headers=None):
    response = data.client.post(ROOT.format(shop) + "/publish", headers=headers or owner_headers(data), json={
        "draft_version": draft_version, "expected_published_version": expected, "confirmed": True,
    })
    assert response.status_code == status, response.text
    return response.json()


def signed(data, bound_scope, *, status="confirmed", sequence=1, display=True, term=True, **override):
    now = data.clock.now
    mutate = status == "confirmed"
    dates = {} if not term else {"access_ends_at": licenses.wire.stamp(now + timedelta(days=30)),
                                "display_until": licenses.wire.stamp(now + timedelta(days=44))}
    body = {
        "schema": "onesell.release-decision.v1", "scope": bound_scope, "release_id": data.pin["release_id"],
        "asset_id": data.pin["asset_id"], "asset_sha256": data.pin["sha256"], "version": data.pin["version"],
        "publisher_id": "verified-studio", "status": status, "sequence": sequence, "checked_at": licenses.wire.stamp(now),
        "display_allowed": display, "edit_allowed": mutate, "publish_allowed": mutate, "update_allowed": mutate,
        "access_ends_at": None, "display_until": None, "updates_until": licenses.wire.stamp(now + timedelta(days=30)),
        "mutation_expires_at": licenses.wire.stamp(now + timedelta(seconds=60)) if mutate else None,
        "confirmation_expires_at": licenses.wire.stamp(now + (timedelta(days=1) if display else timedelta(seconds=60)))
        if display or mutate else None,
        **dates, **override,
    }
    encode = lambda value: urlsafe_b64encode(value).rstrip(b"=")
    payload = licenses.PREFIX + b"." + encode(licenses.wire.canonical_json(body))
    signature = data.key.sign(payload, padding.PKCS1v15(), hashes.SHA256())
    return (payload + b"." + encode(signature)).decode("ascii")


def import_decision(data, shop, request, document):
    from argparse import Namespace
    return licenses._operator_command(Namespace(
        command="import-decision", shop=shop, assignment=request.scope.assignment_id, version=data.pin["version"],
    ), document)


def enroll(data, shop, *, term=True, headers=None, first_display=True):
    from argparse import Namespace
    headers = headers or owner_headers(data)
    enrollment = ROOT.format(shop) + "/license"
    reply = data.client.post(enrollment + "/start", headers=headers)
    assert reply.status_code == 201, reply.text
    start = reply.json()
    assert data.client.post(enrollment + "/confirm", json={"assignment_id": start["assignment_id"]},
                            headers=headers).status_code == 409
    args = Namespace(command="request", shop=shop, assignment=licenses.wire.canonical_uuid(start["assignment_id"]))
    exported = licenses._operator_command(args, None)
    request = licenses.EnrollmentRequest.model_validate_json(licenses.wire.canonical_json(exported["request"]))
    scope = exported["request"]["scope"]
    assert start["code"] == f"1sell-{scope['profile']}:" + exported["request_sha256"]
    assert type(scope["owner_revision"]) is int and "session_id" not in exported["request"]
    token = signed(data, scope, term=term, display=first_display)
    import_decision(data, shop, request, token)
    response = data.client.post(enrollment + "/confirm", json={"assignment_id": start["assignment_id"]}, headers=headers)
    assert response.status_code == 200 and response.json()["can_publish"], response.text
    return request, scope, token


def test_preview_draft_validation_and_delegated_agent(studio, monkeypatch):
    client = studio.client
    first, second = studio.shops
    route = ROOT.format(first)
    headers = owner_headers(studio)
    assert client.get(route).status_code == 401
    assert client.get(route, headers=owner_headers(studio, "active")).status_code == 403
    assert client.get(ROOT.format(second), headers=headers).status_code == 403
    initial = client.get(route + "/preview", headers=headers)
    assert initial.status_code == 200, initial.text
    preview = initial.json()
    document = preview["design"]
    assert preview["products"][0]["id"] == studio.product_ids[0]
    assert preview["products"][0]["primary_image_url"].endswith("/example.webp")
    assert "external.example" not in initial.text
    assert client.get(route, headers=headers).json()["draft"] is None
    invalid = deepcopy(document)
    invalid["hero"]["product_id"] = studio.product_ids[1]
    assert draft(studio, first, invalid).status_code == 422
    invalid["css"] = "body {}"
    assert draft(studio, first, invalid).status_code == 422

    assistant = f"/api/v1/seller/shops/{first}/assistant"
    assert client.put(assistant, headers=headers, json={"blocks": ["appearance_draft"]}).status_code == 200
    grant = client.post(assistant + "/mcp-grants", headers=headers, json={"blocks": ["appearance_draft"]})
    assert grant.status_code == 201, grant.text
    agent = {"Authorization": f"Bearer {grant.json()['token']}"}
    assert client.get(ROOT.format(second), headers=agent).status_code == 401
    draft_response = draft(studio, first, document, headers=agent)
    assert draft_response.status_code == 200, draft_response.text
    state = draft_response.json()
    version = state["draft_version"]
    assert state["can_publish"] is False
    assert state["can_attach_license"] is False
    assert client.post(route + "/validate", headers=agent, json={"draft_version": version}).json()["valid"]
    assert client.post(route + "/diff", headers=agent, json={"design": document}).json()["changes"]
    assert "studio_design" not in client.get(PUBLIC, headers={"Host": studio.hosts[0]}).json()
    publication(studio, first, version, status=403, headers=agent)
    publication(studio, first, version, status=422)
    assert draft(studio, first, document, expected=version).json()["draft_version"] == version
    assert draft(studio, first, document).status_code == 409
    monkeypatch.delenv("STUDIO_DESIGN_ENABLED")
    assert client.get(route, headers=headers).status_code == 404


@pytest.mark.parametrize("mode", ["saas", "on-prem"])
def test_publish_restore_two_stores_grace_expiry_refund_and_owner_revision(studio, monkeypatch, mode):
    first, second = studio.shops
    if mode == "on-prem":
        monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "on-prem")
        monkeypatch.setenv("STUDIO_RELEASE_INSTALLATION_ID", str(uuid4()))
    owner_a = studio.accounts["owner_a"][1]
    owner_b = studio.accounts["owner_b"][1]
    with db._engine.begin() as connection:
        connection.execute(text("UPDATE seller_memberships SET user_id=:new WHERE tenant_id=:shop AND user_id=:old"),
                           {"new": owner_a, "old": owner_b, "shop": second})
    client = studio.client
    request_a, scope_a, initial_token = enroll(studio, first, first_display=False)
    request_b, scope_b, _ = enroll(studio, second, term=False)
    assert scope_a["assignment_id"] != scope_b["assignment_id"]
    assert scope_a["profile"] == ("saas-release-v1" if mode == "saas" else "onprem-release-v1")

    def get_public(shop, index):
        headers = {"Host": studio.hosts[index], "X-Tenant-Id": studio.shops[1-index]} if mode == "saas" else {"X-Tenant-Id": shop}
        result = client.get(PUBLIC, headers=headers)
        assert result.status_code == 200, result.text
        return result.json()

    designs = [studio_design.initial_design([product]) for product in studio.product_ids]
    versions = [draft(studio, shop, document).json()["draft_version"] for shop, document in zip(studio.shops, designs)]
    published_a = publication(studio, first, versions[0])["published_version"]
    published_b = publication(studio, second, versions[1])["published_version"]
    assert "studio_design" not in get_public(first, 0)
    assert get_public(second, 1)["studio_design"] == designs[1]
    display_a = signed(studio, scope_a, sequence=2)
    import_decision(studio, first, request_a, display_a)
    assert get_public(first, 0)["studio_design"] == designs[0]
    assert get_public(first, 0)["settings"]["storefront_version"] == studio.pin["version"]

    alternative = {**designs[0], "accent": "#000000"}
    revision = draft(studio, first, alternative, versions[0]).json()["draft_version"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(client.post, ROOT.format(first) + "/publish", headers=owner_headers(studio), json={
            "draft_version": revision, "expected_published_version": published_a, "confirmed": True,
        }) for _ in range(2)]
        results = [future.result() for future in futures]
    assert sorted(result.status_code for result in results) == [200, 409]
    current = next(result.json()["published_version"] for result in results if result.status_code == 200)
    assert get_public(first, 0)["studio_design"] == alternative
    route = ROOT.format(first)
    restored = client.post(route + "/restore", headers=owner_headers(studio), json={
        "confirmed": True, "target_version": published_a, "expected_published_version": current,
    })
    assert restored.status_code == 200, restored.text
    active = restored.json()["published_version"]
    assert get_public(first, 0)["studio_design"] == designs[0]
    assert active not in {published_a, current}

    studio.clock.now += timedelta(seconds=61)
    assert not client.get(route, headers=owner_headers(studio)).json()["can_publish"]
    publication(studio, first, revision, active, status=422)
    assert get_public(first, 0)["studio_design"] == designs[0]
    studio.clock.now += timedelta(days=1)
    assert get_public(first, 0)["layout"] == "standard"
    assert get_public(second, 1)["layout"] == "standard"

    now = studio.clock.now
    grace = signed(studio, scope_a, sequence=3, status="display_grace", access_ends_at=licenses.wire.stamp(now),
                   display_until=licenses.wire.stamp(now + timedelta(days=14)))
    import_decision(studio, first, request_a, grace)
    assert get_public(first, 0)["studio_design"] == designs[0]
    assert client.get(route, headers=owner_headers(studio)).json()["license"]["status"] == "display_grace"
    publication(studio, first, revision, active, status=422)
    refund = signed(studio, scope_a, sequence=4, status="revoked", display=False, term=False)
    import_decision(studio, first, request_a, refund)
    with pytest.raises(licenses.StudioReleaseError, match="studio_release_observation_stale"):
        import_decision(studio, first, request_a, initial_token)
    assert get_public(first, 0)["layout"] == "standard"
    assert client.get(route, headers=owner_headers(studio)).json()["published"] == designs[0]
    standard = client.post(route + "/restore", headers=owner_headers(studio), json={
        "confirmed": True, "target_version": None, "expected_published_version": active,
    })
    assert standard.status_code == 200 and standard.json()["published"] is None
    history = {entry["version"]: entry for entry in standard.json()["history"]}
    assert history[active]["storefront_id"] == "studio-pro"
    assert history[active]["storefront_version"] == studio.pin["version"]
    switched = history[standard.json()["published_version"]]
    assert switched["storefront_id"] is switched["storefront_version"] is None
    assert standard.json()["draft"] == alternative
    denied = client.post(route + "/restore", headers=owner_headers(studio), json={
        "confirmed": True, "target_version": active, "expected_published_version": switched["version"],
    })
    assert denied.status_code == 422
    import_decision(studio, second, request_b, signed(studio, scope_b, sequence=2, term=False))
    assert get_public(second, 1)["version"] == published_b
    assert get_public(second, 1)["studio_design"] == designs[1]

    params = {"shop": second, "from": owner_a, "to": owner_b}
    for values in (params, {**params, "from": owner_b, "to": owner_a}):
        with db._engine.begin() as connection:
            connection.execute(text("UPDATE seller_memberships SET user_id=:to WHERE tenant_id=:shop AND user_id=:from"), values)
        assert get_public(first, 0)["layout"] == "standard"
        assert get_public(second, 1)["layout"] == "standard"
    with pytest.raises(licenses.StudioReleaseError, match="studio_release_scope_changed"):
        import_decision(studio, second, request_b, signed(studio, scope_b, sequence=3, term=False))


def add_new_current_release(studio):
    from pathlib import Path
    import os

    path = Path(os.environ["STUDIO_RELEASE_PINS_FILE"])
    pins = json.loads(path.read_bytes())
    version = "2.5.0"
    pins["current_version"] = version
    pins["releases"].append({**studio.pin, "release_id": 322, "asset_id": 33, "version": version,
                             "sha256": "b" * 64, "commit_sha": "2" * 40, "name": f"studio-pro-{version}.tgz"})
    path.write_text(json.dumps(pins))
    return version


@pytest.mark.parametrize("mode", ["saas", "on-prem"])
def test_retained_studio_release_stays_editable_and_restorable(studio, monkeypatch, mode):
    first, second = studio.shops
    if mode == "on-prem":
        monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "on-prem")
        monkeypatch.setenv("STUDIO_RELEASE_INSTALLATION_ID", str(uuid4()))
    client, route, headers = studio.client, ROOT.format(first), owner_headers(studio)
    request, scope, _ = enroll(studio, first, term=False)
    initial = studio_design.initial_design(studio.product_ids[:1])
    draft_version = draft(studio, first, initial).json()["draft_version"]
    first_version = publication(studio, first, draft_version)["published_version"]
    edited = {**initial, "accent": "#000000"}
    draft_version = draft(studio, first, edited, draft_version).json()["draft_version"]
    second_version = publication(studio, first, draft_version, first_version)["published_version"]

    retained = studio.pin["version"]
    latest = add_new_current_release(studio)
    state = client.get(route, headers=headers).json()
    assert state["current_release_version"] == latest and state["license"] is None
    assert state["published_license"]["version"] == state["publish_release_version"] == retained
    assert state["can_publish"] is True
    assert {item["version"]: item["can_restore"] for item in state["history"]} == {
        first_version: True, second_version: False,
    }

    publish_stale = {"draft_version": draft_version, "expected_published_version": second_version,
                     "expected_storefront_version": latest, "confirmed": True}
    assert client.post(route + "/publish", headers=headers, json=publish_stale).status_code == 409
    updated = client.post(route + "/publish", headers=headers,
                          json={**publish_stale, "expected_storefront_version": retained})
    assert updated.status_code == 200 and updated.json()["publish_release_version"] == retained
    standard = client.post(route + "/restore", headers=headers, json={
        "target_version": None, "expected_published_version": updated.json()["published_version"], "confirmed": True,
    }).json()["published_version"]
    state = client.get(route, headers=headers).json()
    assert state["published_license"] is None and state["license"] is None and state["publish_release_version"] is None
    assert any(item["version"] == first_version and item["can_restore"] for item in state["history"])
    restore = {"target_version": first_version, "expected_published_version": standard, "confirmed": True}
    seller_appearance = f"/api/v1/seller/shops/{first}/appearance"
    assert client.post(seller_appearance + "/restore", headers=headers, json=restore).status_code == 422
    assert client.post(route + "/restore", headers=owner_headers(studio, "active"), json=restore).status_code == 403
    assert client.post(ROOT.format(second) + "/restore", headers=headers, json=restore).status_code == 403
    assert client.post(route + "/restore", headers=headers,
                       json={**restore, "expected_published_version": second_version}).status_code == 409
    response = client.post(route + "/restore", headers=headers, json=restore)
    assert response.status_code == 200 and response.json()["published"] == initial
    restored = response.json()["published_version"]
    host = {"Host": studio.hosts[0]} if mode == "saas" else {"X-Tenant-Id": first}
    assert client.get(PUBLIC, headers=host).json()["settings"]["storefront_version"] == retained

    if mode == "saas":
        import_decision(studio, first, request, signed(studio, scope, sequence=2, status="revoked", display=False, term=False))
    else:
        owner, other = (studio.accounts[name][1] for name in ("owner_a", "owner_b"))
        with db._engine.begin() as conn:
            for was, becomes in ((owner, other), (other, owner)):
                conn.execute(text("UPDATE seller_memberships SET user_id=:new WHERE tenant_id=:shop AND user_id=:old"),
                             {"shop": first, "old": was, "new": becomes})
    state = client.get(route, headers=headers).json()
    assert state["can_publish"] is False
    assert not any(item["can_restore"] for item in state["history"] if item["storefront_id"] == "studio-pro")
    response = client.post(route + "/restore", headers=headers, json={**restore, "expected_published_version": restored})
    assert response.status_code == 422 and client.get(PUBLIC, headers=host).json()["layout"] == "standard"


def test_suggest_reorders_a_unique_local_title_without_model_context_or_writes(studio, monkeypatch):
    client = studio.client
    shop = studio.shops[0]
    route = ROOT.format(shop)
    headers = owner_headers(studio)
    product = studio.product_ids[0]
    document = studio_design.initial_design([product])
    vases = {"id": "vases", "title": {"ru": "Вазы", "en": "Vases"}, "product_ids": [product]}
    cups = {"id": "cups", "title": {"ru": "Чашки", "en": "Cups"}, "product_ids": [product]}
    document["collections"] = [vases, cups]
    version = draft(studio, shop, document).json()["draft_version"]
    assert client.put(f"/api/v1/seller/shops/{shop}/assistant", headers=headers,
                      json={"blocks": ["appearance_draft"]}).status_code == 200
    monkeypatch.setattr(assistant_model, "configured_model", lambda: "fixture-local-mock")
    monkeypatch.setattr(hosting, "hosting_plan", lambda *_args: ("fixture", None))
    monkeypatch.setattr(hosting, "ai_token_limit", lambda *_args: 30_000)
    calls = []

    async def suggest(tenant_id, model, input_text, instructions, result_type):
        assert tenant_id == shop and model == "fixture-local-mock"
        assert "Вазы" not in instructions and "Чашки" not in instructions and product not in instructions
        calls.append(input_text)
        return result_type(preset=None, typography=None, motion=None, accent=None, hero_title=None,
                           catalog_density=None, first_collection_title="Чашки")

    monkeypatch.setattr(assistant_model, "run_model", suggest)

    def invoke(revision, instruction="Поставь Чашки первыми"):
        return client.post(route + "/suggest", headers=headers, json={"text": instruction, "expected_draft_version": revision})

    result = invoke(version)
    assert result.status_code == 200, result.text
    assert result.json()["design"]["collections"] == [cups, vases]
    assert client.get(route, headers=headers).json()["draft"] == document
    assert invoke(version, "Поменяй цвет").json()["error"]["code"] == "studio_no_suggestion"
    document["collections"] = [cups, vases]
    new_version = draft(studio, shop, document, version).json()["draft_version"]
    assert invoke(new_version).json()["error"]["code"] == "studio_no_suggestion"
    assert invoke(version).status_code == 409
    document["collections"] = [{**vases, "title": cups["title"]}, cups]
    another_version = draft(studio, shop, document, new_version).json()["draft_version"]
    assert invoke(another_version).json()["error"]["code"] == "studio_no_suggestion"
    assert len(calls) == 4


def test_assignment_confirmation_is_session_scoped_and_wrong_signed_pin_is_rejected(studio):
    from argparse import Namespace

    shop = studio.shops[0]
    license_path = ROOT.format(shop) + "/license"
    initial = studio.client.post(license_path + "/start", headers=owner_headers(studio)).json()
    assignment_id = licenses.wire.canonical_uuid(initial["assignment_id"])
    owner = studio.accounts["owner_a"][1]
    alternate = uuid4().hex
    with db._engine.begin() as conn, Session(bind=conn) as session:
        AccessTokensRepository(session).create(owner, alternate, datetime.now(timezone.utc) + timedelta(minutes=5))
    body = {"assignment_id": initial["assignment_id"]}
    assert studio.client.post(license_path + "/confirm", json=body,
                              headers={"Authorization": f"Bearer {alternate}"}).status_code == 404
    request = licenses._operator_command(Namespace(command="request", shop=shop, assignment=assignment_id), None)["request"]
    enrollment = licenses.EnrollmentRequest.model_validate_json(licenses.wire.canonical_json(request))
    for bad in ({"asset_sha256": "0" * 64}, {"publisher_id": "wrong-publisher"}, {"version": "2.4.1"},
                {"scope": {**request["scope"], "owner_revision": str(request["scope"]["owner_revision"])}}):
        document = signed(studio, request["scope"], **bad)
        with pytest.raises(ValueError):
            import_decision(studio, shop, enrollment, document)
    assert studio.client.post(license_path + "/confirm", json=body, headers=owner_headers(studio)).status_code == 409


def test_storefront_policies_are_read_only_scoped_and_tied_to_an_exact_release(studio, monkeypatch, tmp_path):
    client, (first, second) = studio.client, studio.shops
    root = "/api/v1/seller/shops/{}/appearance"
    path = root.format(first) + "/storefront-policies"
    assert client.get(path).status_code == 401
    for role in ("owner_b", "active"):
        assert client.get(path, headers=owner_headers(studio, role)).status_code == 403
    before = client.get(root.format(first), headers=owner_headers(studio)).json()
    reply = client.get(path, headers={**owner_headers(studio), "X-Tenant-Id": second})
    assert reply.status_code == 200 and reply.headers["Cache-Control"] == "no-store"
    assert client.get(root.format(second) + "/storefront-policies", headers=owner_headers(studio, "owner_b")).json() == reply.json()
    assert client.get(root.format(first), headers=owner_headers(studio)).json() == before
    policies = {(item["id"], item["version"]): item for item in reply.json()["items"]}
    assert policies["studio-pro", "1.0.0"]["storage"] == "core_only"
    assert ("studio-pro", "2.4.0") not in policies
    external = policies["independent-demo", "1.0.0"]
    assert external["storage"] == "external" and external["verified"] is False
    rejected = client.put(root.format(first) + "/draft", headers=owner_headers(studio), json={
        "expected_draft_version": None, "settings": {"storefront_id": external["id"], "storefront_version": external["version"]},
    })
    assert rejected.status_code == 422

    fixture = tmp_path / "storefront-policies.json"
    monkeypatch.setattr(storefront_catalog, "policy_snapshot", lambda: storefront_catalog.load_policy_snapshot(fixture))
    for changed in (
        {"schema_version": 1, "items": [external, {**external, "verified": True}]},
        {"schema_version": 1, "items": [{**external, "on_switch": {"ru": "<script>", "en": "Safe"}}]},
        {"schema_version": 1, "items": [{**external, "on_switch": {"ru": "Форма", "en": "See fixture.example"}}]},
    ):
        fixture.write_text(json.dumps(changed))
        refused = client.get(path, headers=owner_headers(studio))
        assert refused.status_code == 503
        assert refused.json()["error"]["code"] == "appearance_storefront_policies_unavailable"
        assert "fixture.example" not in refused.text and "<script>" not in refused.text
