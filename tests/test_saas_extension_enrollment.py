import hashlib
import json
import ssl
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from secrets import token_urlsafe
from threading import Barrier, Thread
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core import db
from src.core.app import create_app
from src.core.repositories.access_tokens import AccessTokensRepository
from src.core.services import (
    saas_extension_verifier as peer, seller_memberships, storefront_catalog, storefront_entitlements,
)

from test_connector_jobs import JOBS, ack, elapse, finish, submission
from test_saas_connector_ownership import owners
from test_seller_memberships import seller_shops


PRODUCT = "connector.ozon"
STUDIO = "storefront.studio-pro"
PROFILE = "/internal/v1/seller/shops/{}/extension-enrollments"
FAKE_TOKEN = "synthetic-core-verifier-credential-for-tests"
CALLBACK_TOKEN = "synthetic-hub-callback-credential-for-tests"


class FixtureHub:
    def __init__(self):
        self.registered = {}
        self.checks = []
        self.status = "pending"
        self.runtime = False
        self.fail = False
        self.purchase_ref = "synthetic.verified.receipt"
        self.bad_digest = False
        self.checked_age = 0
        self.enrollment_minutes = 12

    def respond(self, path, body):
        scope = body["scope"]
        assignment = scope["assignment_id"]
        if self.fail:
            return 503, {}
        if path == peer.REGISTER:
            expected = hashlib.sha256(json.dumps(
                scope, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode()).hexdigest()
            assert expected == body["request_sha256"]
            assert scope["service_id"] == "synthetic-core" and scope["profile"] == "saas-v1"
            assert set(body) == {"scope", "request_sha256"}
            self.registered[assignment] = (scope, expected)
            return 204, None
        assert path == peer.CHECK and set(body) == {"scope", "purpose", "purchase_ref"}
        self.checks.append(body)
        assert self.registered[assignment][0] == scope
        if body["purpose"] == "runtime":
            assert body["purchase_ref"] == self.purchase_ref
        own_scope = dict(scope)
        if self.bad_digest:
            own_scope["template_sha256"] = "0" * 64
        now = peer.now()
        enrollment_deadline = peer.timestamp(scope["expires_at"]) - timedelta(minutes=15 - self.enrollment_minutes)
        return 200, {
            "scope": own_scope, "status": self.status, "checked_at": peer.stamp(now - timedelta(seconds=self.checked_age)),
            "enrollment_expires_at": peer.stamp(enrollment_deadline),
            "purchase_expires_at": peer.stamp(peer.timestamp(scope["expires_at"]) + timedelta(days=30)),
            "grant_expires_at": peer.stamp(now + timedelta(seconds=30)) if self.runtime else None,
            "purchase_ref": self.purchase_ref if self.status == "confirmed" or body["purchase_ref"] is not None else None,
            "runtime_allowed": self.runtime,
        }


@pytest.fixture
def hub(monkeypatch, tmp_path):
    module = FixtureHub()
    cert, key = tmp_path / "server.crt", tmp_path / "server.key"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
        "-keyout", str(key), "-out", str(cert),
    ], check=True, capture_output=True)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            assert self.headers["Authorization"] == f"Bearer {FAKE_TOKEN}"
            assert self.headers.get("Cache-Control") == "no-store"
            status, body = module.respond(self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if body is not None:
                self.wfile.write(json.dumps(body).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        monkeypatch.setenv("SAAS_EXTENSION_VERIFIER_ORIGIN", f"https://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("SAAS_EXTENSION_VERIFIER_CA_FILE", str(cert))
        monkeypatch.setenv("SAAS_EXTENSION_VERIFIER_TOKEN", FAKE_TOKEN)
        monkeypatch.setenv("SAAS_EXTENSION_SERVICE_ID", "synthetic-core")
        try:
            yield module
        finally:
            server.shutdown()
            thread.join(timeout=3)


@pytest.fixture
def installation(owners, hub, monkeypatch):  # noqa: F811
    shop_ids, accounts, tokens = owners
    for flag in ("SAAS_EXTENSION_ENROLLMENT_ENABLED", "SAAS_CONNECTOR_ASSIGNMENTS_ENABLED",
                 "SAAS_EXTENSION_STUDIO_TEST_ENABLED"):
        monkeypatch.setenv(flag, "1")
    hosts = [f"{shop}.example.test" for shop in shop_ids]
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps(dict(zip(hosts, shop_ids))))
    monkeypatch.setenv("SAAS_EXTENSION_OWNER_CALLBACK_TOKEN", CALLBACK_TOKEN)
    client = TestClient(create_app())
    try:
        yield client, shop_ids, accounts, tokens, hosts
    finally:
        client.close()
        with db._engine.begin() as conn:
            for shop in shop_ids:
                for table in ("saas_connector_assignment_revocations", "saas_connector_assignments",
                              "saas_extension_enrollment_registered",
                              "saas_studio_purchase_shops", "saas_extension_enrollments", "connector_jobs",
                              "storefront_appearance_templates", "storefront_appearance", "storefront_appearance_publications"):
                    conn.execute(text(f"DELETE FROM {table} WHERE tenant_id=:shop"), {"shop": shop})
                conn.execute(text("DELETE FROM api_keys WHERE tenant_id=:shop"), {"shop": shop})


def headers(token):
    return {"Authorization": f"Bearer {token}"}


def submit(client, shop, token, action, **data):
    response = client.post(PROFILE.format(shop) + "/" + action, headers=headers(token), json=data)
    assert "no-store" in response.headers["Cache-Control"]
    return response


def start(client, shop, token, product=PRODUCT):
    started = submit(client, shop, token, "start", product_id=product)
    assert started.status_code == 201
    return started.json()


def test_local_status_never_consumes_the_hub_claim_and_a_fresh_session_can_finish(installation, hub, monkeypatch):
    client, (first, second), accounts, tokens, _ = installation
    owner = tokens["owner_a"]
    assert client.post(PROFILE.format(first) + "/start", json={"product_id": PRODUCT}).status_code == 401
    assert submit(client, first, tokens["active"], "start", product_id=PRODUCT).status_code == 403
    assert submit(client, second, owner, "start", product_id=PRODUCT).status_code == 403
    initial = start(client, first, owner)
    ident = initial["assignment_id"]
    scope, suffix = hub.registered[ident]
    assert initial["code"] == "1sell-saas-v1:" + suffix
    for selector in ({"assignment_id": ident}, {"product_id": PRODUCT}):
        status = submit(client, first, owner, "status", **selector)
        assert status.json() == {"assignment_id": ident, "status": "pending", "expires_at": initial["expires_at"],
                                 "issuance_ready": False}
    assert submit(client, first, owner, "status", product_id=PRODUCT, assignment_id=ident).status_code == 422
    assert not hub.checks
    another = token_urlsafe(32)
    with db._engine.begin() as conn, Session(bind=conn) as session:
        AccessTokensRepository(session).create(accounts["owner_a"][1], another, datetime.now(timezone.utc) + timedelta(minutes=5))
        session.commit()
    assert submit(client, first, another, "status", assignment_id=ident).status_code == 404
    assert submit(client, first, another, "confirm", assignment_id=ident).status_code == 404
    instant = peer.timestamp(scope["expires_at"])
    monkeypatch.setattr(peer, "now", lambda: instant)
    assert submit(client, first, owner, "status", assignment_id=ident).json()["status"] == "expired"
    assert not hub.checks
    fresh = start(client, first, another)
    hub.status = "confirmed"
    accepted = submit(client, first, another, "confirm", assignment_id=fresh["assignment_id"])
    assert accepted.json()["status"] == "confirmed"
    assert accepted.json()["expires_at"] > fresh["expires_at"]
    assert submit(client, first, another, "confirm", assignment_id=fresh["assignment_id"]).json() == accepted.json()
    later = instant + timedelta(seconds=930)
    monkeypatch.setattr(peer, "now", lambda: later)
    assert submit(client, first, owner, "status", product_id=PRODUCT).json() == accepted.json()
    assert submit(client, first, owner, "status", assignment_id=fresh["assignment_id"]).status_code == 404
    assert submit(client, first, owner, "confirm", assignment_id=fresh["assignment_id"]).status_code == 404
    hub.fail = True
    assert submit(client, first, owner, "start", product_id=PRODUCT).status_code == 503
    assert submit(client, first, owner, "status", product_id=PRODUCT).json() == {
        **accepted.json(), "status": "unavailable", "expires_at": None,
    }
    hub.fail = False
    assert submit(client, first, owner, "status", product_id=PRODUCT).json() == accepted.json()
    assert suffix not in accepted.text and hub.purchase_ref not in accepted.text
    with db.session_scope(tenant_id=first) as session:
        assert session.scalar(text("SELECT count(*) FROM saas_connector_assignments")) == 1
    assert not any("extension-enrollments" in path for path in client.get("/openapi.json").json()["paths"])


def test_gates_peer_failures_partial_confirmation_and_lost_ownership(installation, hub, monkeypatch):
    client, (first, _), accounts, tokens, _ = installation
    owner = tokens["owner_a"]
    monkeypatch.delenv("SAAS_EXTENSION_VERIFIER_TOKEN")
    assert submit(client, first, owner, "start", product_id=PRODUCT).status_code == 503
    monkeypatch.setenv("SAAS_EXTENSION_VERIFIER_TOKEN", FAKE_TOKEN)
    initial = start(client, first, owner)
    ident = initial["assignment_id"]
    for status in ("pending", "unavailable"):
        hub.status = status
        assert submit(client, first, owner, "confirm", assignment_id=ident).json()["status"] == status
    hub.fail = True
    assert submit(client, first, owner, "confirm", assignment_id=ident).json()["status"] == "unavailable"
    hub.fail = False
    hub.status = "confirmed"
    hub.checked_age = 31
    assert submit(client, first, owner, "confirm", assignment_id=ident).json()["status"] == "unavailable"
    hub.checked_age = 0
    with db._engine.begin() as conn:
        for actor in ("owner_b", "owner_a"):
            conn.execute(text("UPDATE seller_memberships SET user_id=:user WHERE tenant_id=:shop AND role='owner'"),
                         {"shop": first, "user": accounts[actor][1]})
    assert submit(client, first, owner, "confirm", assignment_id=ident).status_code == 409
    with db.session_scope(tenant_id=first) as session:
        assert session.scalar(text("SELECT count(*) FROM saas_connector_assignments")) == 0


@pytest.mark.parametrize("changed", ["ownership", "session"])
def test_start_withholds_code_if_owner_changes_after_hub_callback(installation, hub, monkeypatch, changed):
    client, (shop, _), accounts, tokens, _ = installation
    original_response = hub.respond

    def register_then_change_owner(path, body):
        assert path == peer.REGISTER
        witness = client.post("/internal/v1/extensions/owner-check", headers=headers(CALLBACK_TOKEN), json={
            "scope": body["scope"], "purpose": "register",
        })
        assert witness.status_code == 200
        registered = original_response(path, body)
        with db._engine.begin() as conn:
            if changed == "ownership":
                for actor in ("owner_b", "owner_a"):
                    conn.execute(text("UPDATE seller_memberships SET user_id=:user WHERE tenant_id=:shop AND role='owner'"),
                                 {"shop": shop, "user": accounts[actor][1]})
            else:
                conn.execute(text("UPDATE access_tokens SET revoked_at=clock_timestamp() WHERE user_id=:user"),
                             {"user": accounts["owner_a"][1]})
        return registered

    monkeypatch.setattr(hub, "respond", register_then_change_owner)
    denied = submit(client, shop, tokens["owner_a"], "start", product_id=PRODUCT)
    assert denied.status_code == (409 if changed == "ownership" else 403)
    _, suffix = next(iter(hub.registered.values()))
    assert suffix not in denied.text and "1sell-saas-v1:" not in denied.text
    with db.session_scope(tenant_id=shop) as session:
        assert session.scalar(text("SELECT count(*) FROM saas_extension_enrollment_registered")) == 0


@pytest.mark.parametrize("terminal", ["revoked", "expired"])
def test_product_lookup_prefers_confirmed_assignment_to_newer_tabs(installation, hub, monkeypatch, terminal):
    client, (shop, _), accounts, tokens, _ = installation
    owner = tokens["owner_a"]
    second_session = token_urlsafe(32)
    now = datetime.now(timezone.utc)
    with db._engine.begin() as conn, Session(bind=conn) as session:
        AccessTokensRepository(session).create(accounts["owner_a"][1], second_session, now + timedelta(hours=2))
        session.commit()
    monkeypatch.setattr(peer, "now", lambda: now)
    accepted_tab = start(client, shop, owner)
    now += timedelta(seconds=1)
    later_tab = start(client, shop, owner)
    other_session_tab = start(client, shop, second_session)
    hub.status = "confirmed"
    bound = submit(client, shop, owner, "confirm", assignment_id=accepted_tab["assignment_id"]).json()
    assert bound["status"] == "confirmed"
    for session_token in (owner, second_session):
        assert submit(client, shop, session_token, "status", product_id=PRODUCT).json() == bound
    assert submit(client, shop, second_session, "status", assignment_id=bound["assignment_id"]).status_code == 404
    assert submit(client, shop, second_session, "confirm", assignment_id=later_tab["assignment_id"]).status_code == 404
    assert submit(client, shop, owner, "status", assignment_id=later_tab["assignment_id"]).json()["status"] == "pending"
    now += timedelta(minutes=16)
    for session_token in (owner, second_session):
        assert submit(client, shop, session_token, "status", product_id=PRODUCT).json() == bound
    assert submit(client, shop, second_session, "status", assignment_id=other_session_tab["assignment_id"]).json()["status"] == "expired"

    hub.status = terminal
    refreshed = start(client, shop, second_session)
    assert submit(client, shop, owner, "status", product_id=PRODUCT).json()["status"] == terminal
    assert submit(client, shop, second_session, "status", product_id=PRODUCT).json() == {
        "assignment_id": refreshed["assignment_id"], "status": "pending",
        "expires_at": refreshed["expires_at"], "issuance_ready": False,
    }
    assert submit(client, shop, owner, "confirm", assignment_id=refreshed["assignment_id"]).status_code == 404


def test_uuid_with_a_different_expected_product_in_the_same_session_is_rejected_before_hub(installation, hub):
    client, (first, _), _, tokens, _ = installation
    owner = tokens["owner_a"]
    start(client, first, owner, PRODUCT)
    other = start(client, first, owner, "connector.wildberries")
    for action in ("status", "confirm"):
        denied = submit(client, first, owner, action, assignment_id=other["assignment_id"], expected_product_id=PRODUCT)
        assert denied.status_code == 404
    assert submit(client, first, owner, "status", product_id=PRODUCT, expected_product_id=PRODUCT).status_code == 422
    assert not hub.checks
    hub.status = "confirmed"
    accepted = submit(client, first, owner, "confirm", assignment_id=other["assignment_id"],
                      expected_product_id="connector.wildberries")
    assert accepted.json()["status"] == "confirmed"


def test_peer_owner_callback_and_product_recovery_after_ownership_changes(installation, hub, monkeypatch):
    client, (first, _), accounts, tokens, _ = installation
    owner = tokens["owner_a"]
    ticket = start(client, first, owner)
    scope = hub.registered[ticket["assignment_id"]][0]
    witness = "/internal/v1/extensions/owner-check"
    auth = headers(CALLBACK_TOKEN)
    assert client.post(witness, json={"scope": scope, "purpose": "register"}).status_code == 401
    assert client.post(witness, headers=auth, json={"scope": {**scope, "nonce": "0"*64},
                                                    "purpose": "register"}).status_code == 404
    assert client.post(witness, headers=auth, json={"scope": scope, "purpose": "runtime"}).status_code == 404
    before = len(hub.checks)
    result = client.post(witness, headers=auth, json={"scope": scope, "purpose": "register"})
    assert result.status_code == 200 and result.json()["scope"] == scope
    assert set(result.json()) == {"scope", "checked_at"}
    assert len(hub.checks) == before
    hub.status = "confirmed"
    assert submit(client, first, owner, "confirm", assignment_id=ticket["assignment_id"]).json()["status"] == "confirmed"
    monkeypatch.setattr(peer, "now", lambda: peer.timestamp(scope["expires_at"]))
    assert client.post(witness, headers=auth, json={"scope": scope, "purpose": "enrollment"}).status_code == 410
    assert client.post(witness, headers=auth, json={"scope": scope, "purpose": "runtime"}).status_code == 200
    with db._engine.begin() as conn:
        for actor in ("owner_b", "owner_a"):
            conn.execute(text("UPDATE seller_memberships SET user_id=:user WHERE tenant_id=:shop AND role='owner'"),
                         {"shop": first, "user": accounts[actor][1]})
    assert client.post(witness, headers=auth, json={"scope": scope, "purpose": "runtime"}).status_code == 409
    assert submit(client, first, owner, "status", product_id=PRODUCT).status_code == 404


def test_studio_requires_exact_preset_and_live_grant_then_falls_back_without_removing_content(installation, hub, monkeypatch):
    client, (first, second), _, tokens, hosts = installation
    owner = tokens["owner_a"]
    started = start(client, first, owner, STUDIO)
    ident = started["assignment_id"]
    with monkeypatch.context() as permissions:
        permissions.setitem(seller_memberships.ROLE_OPERATIONS, "owner", ("integrations.manage",))
        assert submit(client, first, owner, "start", product_id=STUDIO).status_code == 403
        assert submit(client, first, owner, "status", assignment_id=ident).status_code == 403
        assert submit(client, first, owner, "confirm", assignment_id=ident).status_code == 403
    card = next(card for card in storefront_catalog.snapshot()["items"] if card["id"] == "studio-pro")
    assert hub.registered[ident][0]["template_sha256"] == storefront_entitlements.card_digest(card)
    hub.status = "confirmed"
    hub.bad_digest = True
    assert submit(client, first, owner, "confirm", assignment_id=ident).json()["status"] == "unavailable"
    hub.bad_digest = False
    assert submit(client, first, owner, "confirm", assignment_id=ident).json()["status"] == "confirmed"
    original_response = hub.respond
    open_connections = []

    def observe_runtime(path, body):
        if body.get("purpose") == "runtime":
            open_connections.append(db._engine.pool.checkedout())
        return original_response(path, body)

    monkeypatch.setattr(hub, "respond", observe_runtime)
    endpoint = f"/api/v1/seller/shops/{first}/appearance"
    draft = {"expected_draft_version": None, "settings": {
        "storefront_id": "studio-pro", "storefront_version": "1.0.0", "brand": "Synthetic Brand",
    }}
    assert client.put(endpoint + "/draft", headers=headers(owner), json=draft).status_code == 422
    hub.runtime = True
    saved = client.put(endpoint + "/draft", headers=headers(owner), json=draft)
    assert saved.status_code == 200
    published = client.post(endpoint + "/publish", headers=headers(owner), json={
        "draft_version": saved.json()["draft_version"], "expected_published_version": None, "confirmed": True,
    })
    assert published.status_code == 200
    public = client.get("/api/v1/meta/appearance", headers={"Host": hosts[0]})
    assert public.json()["layout"] == "editorial"
    other = start(client, second, tokens["owner_b"], STUDIO)
    assert submit(client, second, tokens["owner_b"], "confirm", assignment_id=other["assignment_id"]).status_code == 409
    hub.status = "revoked"
    fallback = client.get("/api/v1/meta/appearance", headers={"Host": hosts[0]}).json()
    assert fallback["layout"] == "standard" and fallback["version"] == public.json()["version"]
    assert fallback["settings"]["brand"] == "Synthetic Brand"
    assert submit(client, first, owner, "confirm", assignment_id=ident).json()["status"] == "revoked"
    hub.status = "confirmed"
    assert client.get("/api/v1/meta/appearance", headers={"Host": hosts[0]}).json()["layout"] == "standard"
    assert open_connections and set(open_connections) == {0}


def test_concurrent_confirm_and_worker_use_distinct_live_authority(installation, hub):
    client, (first, _), _, tokens, _ = installation
    owner = tokens["owner_a"]
    ident = start(client, first, owner)["assignment_id"]
    hub.status = "confirmed"
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(submit, client, first, owner, "confirm", assignment_id=ident) for _ in range(2)]
        for attempt in attempts:
            assert attempt.result(timeout=10).json()["status"] == "confirmed"
    worker = token_urlsafe(32)
    with db._engine.begin() as conn:
        conn.execute(text("INSERT INTO api_keys (key, role, tenant_id) VALUES (:key, 'connector:saas-v1-ozon-sandbox', :shop)"),
                     {"key": worker, "shop": first})
    preflight = "/internal/v1/extensions/worker/check"
    assert client.post(preflight, headers=headers(worker)).status_code == 403
    hub.runtime = True
    assert client.post(preflight, headers=headers(worker)).status_code == 204
    pending = client.get("/internal/v1/jobs", headers=headers(worker))
    assert pending.headers["X-Connector-Channel"] == "ozon-sandbox"
    hub.status = "revoked"
    assert client.post(preflight, headers=headers(worker)).status_code == 403
    assert client.get("/internal/v1/jobs", headers=headers(worker)).status_code == 403


def test_worker_rechecks_local_owner_after_unlocked_callback(installation, hub, monkeypatch):
    client, (first, _), accounts, tokens, _ = installation
    owner = tokens["owner_a"]
    ident = start(client, first, owner)["assignment_id"]
    hub.status = "confirmed"
    assert submit(client, first, owner, "confirm", assignment_id=ident).json()["status"] == "confirmed"
    hub.runtime = True
    worker = token_urlsafe(32)
    with db._engine.begin() as conn:
        conn.execute(text("INSERT INTO api_keys (key, role, tenant_id) VALUES (:key, 'connector:saas-v1-ozon-sandbox', :shop)"),
                     {"key": worker, "shop": first})
    original_response = hub.respond
    callbacks = []

    def transfer_during_callback(path, body):
        assert body["purpose"] == "runtime"
        callbacks.append(db._engine.pool.checkedout())
        witness = client.post("/internal/v1/extensions/owner-check", headers=headers(CALLBACK_TOKEN), json={
            "scope": body["scope"], "purpose": "runtime",
        })
        assert witness.status_code == 200
        with db._engine.begin() as conn:
            conn.execute(text("UPDATE seller_memberships SET user_id=:new WHERE tenant_id=:shop AND role='owner'"),
                         {"shop": first, "new": accounts["owner_b"][1]})
        return original_response(path, body)

    monkeypatch.setattr(hub, "respond", transfer_during_callback)
    response = client.post("/internal/v1/extensions/worker/check", headers=headers(worker))
    assert response.status_code == 403 and callbacks == [0]


@pytest.fixture
def hosted_jobs(installation, hub, monkeypatch):
    client, (shop, other), _, tokens, _ = installation
    owner = tokens["owner_a"]
    ident = start(client, shop, owner)["assignment_id"]
    hub.status = "confirmed"
    assert submit(client, shop, owner, "confirm", assignment_id=ident).json()["status"] == "confirmed"
    hub.runtime = True
    operator = ("operator", token_urlsafe(32))
    monkeypatch.setenv("CORE_OPERATOR_PASSWORD", operator[1])
    keys = {channel: token_urlsafe(32) for channel in ("saas-v1-ozon-sandbox", "ozon-sandbox")}
    with db._engine.begin() as conn:
        conn.execute(text("INSERT INTO api_keys (key, role, tenant_id) VALUES (:key, :role, :shop)"), [
            {"key": key, "role": f"connector:{channel}", "shop": shop} for channel, key in keys.items()
        ])
    return client, operator, shop, other, keys


def test_hosted_write_with_expired_lease_is_terminal_for_two_workers(hosted_jobs):
    client, operator, shop, other, keys = hosted_jobs
    channel = "saas-v1-ozon-sandbox"
    key = keys[channel]
    body = {**submission(shop, channel=channel, attempts=3), "type": "push_statuses"}
    created = client.post(JOBS, auth=operator, json=body)
    assert created.status_code == 201, created.text
    job = created.json()
    lease = ack(client, key, job).json()
    assert lease["attempt"] == 1 and ack(client, key, job, claim_id=lease["claim_id"]).json() == lease
    elapse(job["id"])

    for outcome in ("succeeded", "retry"):
        late = finish(client, key, lease, outcome)
        assert late.status_code == 409 and late.json()["error"]["code"] == "job_lease_expired"
    same = ack(client, key, job, claim_id=lease["claim_id"])
    assert same.status_code == 409 and same.json()["error"]["code"] == "job_claim_expired"
    barrier = Barrier(2)

    def claim_as_new_worker():
        barrier.wait(timeout=10)
        return ack(client, key, lease)

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending_claims = [pool.submit(claim_as_new_worker) for _ in range(2)]
        responses = [future.result(timeout=15) for future in pending_claims]
    assert [response.status_code for response in responses] == [409, 409]
    assert all(response.json()["error"]["code"] == "job_unavailable" for response in responses)
    assert client.get(JOBS, headers=headers(key)).json() == []
    assert client.get(JOBS, headers=headers(key), params={"type": "push_statuses"}).json() == []
    assert ack(client, keys["ozon-sandbox"], lease).status_code == 404

    dead_path = f"{JOBS}/dead-letter/{shop}/{channel}"
    report, = client.get(dead_path, auth=operator).json()
    assert report["id"] == job["id"] and report["reason"] == "lease_expired"
    assert report["attempt"] == 1 and report["max_attempts"] == 3
    assert client.get(f"{JOBS}/dead-letter/{other}/{channel}", auth=operator).json() == []
    replay = client.post(JOBS, auth=operator, json=body)
    assert replay.status_code == 200 and replay.json()["id"] == job["id"]
    assert client.get(JOBS, headers=headers(key)).json() == []


def test_hosted_job_explicit_retry_and_other_expired_leases(hosted_jobs):
    client, operator, shop, _, keys = hosted_jobs
    hosted = "saas-v1-ozon-sandbox"

    def submit_job(channel, job_type):
        response = client.post(JOBS, auth=operator, json={**submission(shop, channel=channel), "type": job_type})
        assert response.status_code == 201, response.text
        return response.json()

    key = keys[hosted]
    write = submit_job(hosted, "push_statuses")
    lease = ack(client, key, write).json()
    # A provider preflight throttled the worker before any write was attempted.
    safe_error = {"code": "provider_or_core_http_error", "status": 429}
    retry = finish(client, key, lease, "retry", **safe_error)
    assert retry.status_code == 200 and retry.json()["status"] == "retry_scheduled"
    assert finish(client, key, lease, "retry", **safe_error).json() == retry.json()
    assert client.get(JOBS, headers=headers(key)).json() == []
    elapse(write["id"])
    scheduled, = client.get(JOBS, headers=headers(key)).json()
    assert scheduled["id"] == write["id"] and scheduled["attempt"] == 1
    next_lease = ack(client, key, scheduled).json()
    assert next_lease["attempt"] == 2
    done = finish(client, key, next_lease, "succeeded", transferred=1)
    assert done.status_code == 200 and done.json()["status"] == "succeeded"
    with db._engine.begin() as conn:
        conn.execute(text("UPDATE connector_jobs SET lease_end=clock_timestamp() WHERE id=:id"), {"id": write["id"]})
    replay = finish(client, key, next_lease, "succeeded", transferred=1)
    assert replay.status_code == 200 and replay.json() == done.json()

    for channel, job_type in ((hosted, "pull_orders"), ("ozon-sandbox", "push_statuses")):
        job = submit_job(channel, job_type)
        assert ack(client, keys[channel], job).status_code == 200
        elapse(job["id"])
        listed, = client.get(JOBS, headers=headers(keys[channel])).json()
        assert listed["id"] == job["id"] and listed["attempt"] == 1
        reclaimed = ack(client, keys[channel], listed)
        assert reclaimed.status_code == 200 and reclaimed.json()["attempt"] == 2
        assert client.get(f"{JOBS}/dead-letter/{shop}/{channel}", auth=operator).json() == []
