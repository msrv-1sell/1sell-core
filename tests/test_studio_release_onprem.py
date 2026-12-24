import base64
import json
import ssl
import subprocess
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import monotonic, sleep
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from test_saas_connector_ownership import owners
from test_seller_memberships import seller_shops
from test_studio_design import (
    PUBLIC,
    ROOT,
    add_new_current_release,
    draft,
    owner_headers,
    publication,
    signed,
    studio,
)

from src.core import db
from src.core.app import create_app
from src.core.services import storefront_appearance as appearance
from src.core.services import studio_design
from src.core.services import studio_release as licenses
from src.core.services import studio_release_onprem as delivery
from src.core.tasks import studio_release as studio_task
from src.core.tasks.studio_release import refresh_onprem_release
from test_studio_release_secrets import install_file_sources

LOCAL = "/internal/v1/extensions/onprem-release-owner-check"
CREDENTIAL = "synthetic-local-studio-witness-0000"


@pytest.fixture
def feed(studio, monkeypatch, tmp_path):
    studio.clock.now = datetime.now(timezone.utc)
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "on-prem")
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_ENABLED", "1")
    monkeypatch.setenv("STUDIO_RELEASE_INSTALLATION_ID", str(uuid4()))
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_OWNER_REF_KEY", "a" * 64)
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_LOCAL_WITNESS_TOKEN", CREDENTIAL)
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_SHOP_ID", studio.shops[0])
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_VERSION", studio.pin["version"])

    def pem(name, *args):
        cert, key = tmp_path / (name + ".crt"), tmp_path / (name + ".key")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", f"/CN={name}", "-keyout", str(key), "-out", str(cert), *args],
                       check=True, capture_output=True)
        return cert, key

    ca, server_key = pem("127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1")
    client_cert, client_key = pem("recipient")
    foreign_cert, foreign_key = pem("other")
    clients = tmp_path / "clients.pem"
    clients.write_bytes(client_cert.read_bytes() + foreign_cert.read_bytes())
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_CA_FILE", str(ca))
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_CERT_FILE", str(client_cert))
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_KEY_FILE", str(client_key))
    expected = ssl.PEM_cert_to_DER_cert(client_cert.read_text())
    state = {"status": 200, "sequence": 1, "seen": [], "nonce": set(), "decision": "confirmed",
             "replay": None, "foreign": (foreign_cert, foreign_key), "during": None}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            assert self.path == delivery.DECISION_PATH
            assert "Content-Length" not in self.headers
            self.respond()

        def do_POST(self):
            assert self.path == delivery.ENROLLMENT_PATH
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            assert raw == licenses.wire.canonical_json(json.loads(raw))
            self.respond(raw)

        def respond(self, raw=None):
            if not state.get("concurrent"):
                assert db._engine.pool.checkedout() == 0
            assert "Authorization" not in self.headers
            if self.connection.getpeercert(binary_form=True) != expected:
                self.send_response(404)
                self.end_headers()
                return
            envelope, = self.headers.get_all(delivery.WITNESS_HEADER)
            envelope = json.loads(base64.urlsafe_b64decode(envelope + "=" * (-len(envelope) % 4)))
            nonce, request, witness = envelope["nonce"], envelope["request"], envelope["witness"]
            assert envelope["schema"] == "onesell.studio-owner-witness.v1"
            assert len(nonce) == 64 and nonce not in state["nonce"]
            state["nonce"].add(nonce)
            assert request["scope"] == witness["scope"] and request["publication_version"] == witness["publication_version"]
            if raw is not None:
                saved = licenses.EnrollmentRequest.model_validate_json(raw)
                assert request["purpose"] == "enrollment"
                assert request["request_sha256"] == licenses.request_digest(saved)
            assert witness["published"] == (request["purpose"] == "publication")
            store = request["scope"]["store_id"]
            assert store in state.get("allowed_stores", (studio.shops[0],))
            assert request["scope"]["installation_id"] == str(
                licenses.trust_configuration().installation_id)
            state["seen"].append(envelope)
            if state["during"]:
                state["during"]()
            http_status = 503 if store == state.get("unavailable_store") else state["status"]
            self.send_response(http_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "private, no-store")
            self.end_headers()
            if http_status == 200:
                state["sequence"] += 1
                status = state.get("decisions", {}).get(store, state["decision"])
                document = state["replay"] or signed(
                    studio, request["scope"], sequence=state["sequence"], status=status,
                    display=witness["published"] and status == "confirmed", term=False,
                )
                state["last"] = document
                response = json.dumps({"document": document}).encode()
                if not state.get("slow"):
                    self.wfile.write(response)
                    return
                try:
                    for part in range(0, len(response), 256):
                        self.wfile.write(response[part:part + 256])
                        self.wfile.flush()
                        sleep(0.12)
                except OSError:
                    pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(ca, server_key)
        tls.load_verify_locations(clients)
        tls.verify_mode = ssl.CERT_REQUIRED
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        monkeypatch.setenv("STUDIO_RELEASE_MTLS_ORIGIN", f"https://127.0.0.1:{server.server_port}")
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield state
        finally:
            server.shutdown()
            thread.join(timeout=3)


def prepare(studio, monkeypatch):
    first = studio.shops[0]
    route = ROOT.format(first)
    started = studio.client.post(route + "/license/start", headers=owner_headers(studio))
    assert started.status_code == 201, started.text
    assignment = licenses.wire.canonical_uuid(started.json()["assignment_id"])
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_ASSIGNMENT_ID", str(assignment))
    exported = licenses._operator_command(Namespace(command="request", shop=first, assignment=assignment), None)
    request = licenses.EnrollmentRequest.model_validate_json(licenses.wire.canonical_json(exported["request"]))
    return route, request, exported["request_sha256"]


def confirm(studio, route, request):
    scope = request.scope.model_dump(mode="json")
    result = studio.client.post(route + "/license/confirm", headers=owner_headers(studio),
                                json={"assignment_id": scope["assignment_id"]})
    assert result.status_code == 200, result.text


def test_onprem_mtls_preserves_scope_restart_expiry_and_revocation(studio, feed, monkeypatch, tmp_path):
    install_file_sources(monkeypatch, tmp_path, "STUDIO_RELEASE_MTLS_OWNER_REF_KEY")
    route, request, _ = prepare(studio, monkeypatch)
    confirm(studio, route, request)
    first, second = studio.shops
    authoring = studio_design.initial_design(studio.product_ids[:1])
    revision = draft(studio, first, authoring).json()["draft_version"]
    public = {"X-Tenant-Id": first}
    assert refresh_onprem_release() == "confirmed"
    with monkeypatch.context() as conflict:
        conflict.setenv("STUDIO_RELEASE_MTLS_OWNER_REF_KEY", "a" * 64)
        count = len(feed["seen"])
        assert refresh_onprem_release() == "unavailable"
        assert len(feed["seen"]) == count
    assert feed["seen"][-1]["request"]["purpose"] == "runtime"
    with pytest.raises(licenses.StudioReleaseError):
        delivery.refresh(second)
    state = publication(studio, first, revision)
    assert studio.client.get(PUBLIC, headers=public).json()["layout"] == "standard"
    studio.clock.now = datetime.now(timezone.utc) + timedelta(seconds=1)
    assert refresh_onprem_release() == "confirmed"
    assert feed["seen"][-1]["witness"]["publication_version"] == state["published_version"]
    reloaded = TestClient(create_app())
    assert reloaded.get(PUBLIC, headers=public).json()["studio_design"] == authoring
    assert "studio_design" not in reloaded.get(PUBLIC, headers={"X-Tenant-Id": second}).json()

    last = feed["last"]
    old_cert, old_key = delivery.os.environ["STUDIO_RELEASE_MTLS_CERT_FILE"], delivery.os.environ["STUDIO_RELEASE_MTLS_KEY_FILE"]
    foreign_cert, foreign_key = feed["foreign"]
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_CERT_FILE", str(foreign_cert))
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_KEY_FILE", str(foreign_key))
    assert refresh_onprem_release() == "unavailable"
    assert reloaded.get(PUBLIC, headers=public).json()["layout"] == "standard"

    monkeypatch.setenv("STUDIO_RELEASE_MTLS_CERT_FILE", old_cert)
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_KEY_FILE", old_key)
    studio.clock.now += timedelta(seconds=1)
    feed["replay"] = last
    assert refresh_onprem_release() == "unavailable"
    feed["replay"] = None
    studio.clock.now += timedelta(seconds=1)
    assert refresh_onprem_release() == "confirmed"
    feed["status"] = 503
    assert refresh_onprem_release() == "unavailable"
    assert reloaded.get(PUBLIC, headers=public).json()["studio_design"] == authoring
    publication(studio, first, revision, state["published_version"], status=503)
    studio.clock.now += timedelta(days=1, seconds=1)
    assert reloaded.get(PUBLIC, headers=public).json()["layout"] == "standard"
    feed.update(status=200, decision="revoked")
    assert refresh_onprem_release() == "revoked"
    studio.clock.now += timedelta(seconds=1)
    feed["decision"] = "confirmed"
    assert refresh_onprem_release() == "unavailable"
    assert reloaded.get(PUBLIC, headers=public).json()["layout"] == "standard"
    current = studio.client.get(route, headers=owner_headers(studio)).json()
    assert current["published_version"] == state["published_version"]


def test_onprem_witness_checks_original_session_and_fences_owner_race(studio, feed, monkeypatch, tmp_path):
    install_file_sources(monkeypatch, tmp_path, "STUDIO_RELEASE_MTLS_LOCAL_WITNESS_TOKEN")
    route, request, digest = prepare(studio, monkeypatch)
    first = studio.shops[0]
    scope = request.scope.model_dump(mode="json")
    request_data = {"scope": scope, "purpose": "enrollment", "request_sha256": digest,
                    "release_id": studio.pin["release_id"], "asset_sha256": studio.pin["sha256"],
                    "publication_version": None}
    local = TestClient(studio.client.app, client=("127.0.0.1", 51940))
    internal = {"Authorization": "Bearer " + CREDENTIAL}
    assert studio.client.post(LOCAL, headers=internal, json=request_data).status_code == 404
    assert local.post(LOCAL, headers=owner_headers(studio), json=request_data).status_code == 401
    assert local.post(LOCAL, headers=internal, json=request_data).status_code == 200
    with monkeypatch.context() as conflict:
        conflict.setenv("STUDIO_RELEASE_MTLS_LOCAL_WITNESS_TOKEN", CREDENTIAL)
        assert local.post(LOCAL, headers=internal, json=request_data).status_code == 404
    assert local.post(LOCAL, headers=internal, json={**request_data, "request_sha256": "0"*64}).status_code == 404
    assert local.post(LOCAL, headers=internal, json={**request_data, "scope": {
        **scope, "installation_id": str(uuid4()),
    }}).status_code == 404
    before = studio.clock.now
    studio.clock.now = licenses.wire.timestamp(request.expires_at)
    assert local.post(LOCAL, headers=internal, json=request_data).status_code == 410
    studio.clock.now = before
    confirm(studio, route, request)

    def transfer():
        owner = studio.accounts["owner_a"][1]
        replacement = studio.accounts["owner_b"][1]
        with db._engine.begin() as conn:
            conn.execute(text("UPDATE seller_memberships SET user_id=:new WHERE tenant_id=:shop AND user_id=:old"),
                         {"shop": first, "old": owner, "new": replacement})

    count = len(feed["seen"])
    feed["during"] = transfer
    assert refresh_onprem_release() == "unavailable"
    assert len(feed["seen"]) == count + 1
    assert refresh_onprem_release() == "unavailable"
    assert len(feed["seen"]) == count + 1
    assert local.post(LOCAL, headers=internal, json=request_data).status_code == 409


def test_onprem_confirmation_revalidates_buyer_session_after_network(studio, feed, monkeypatch):
    route, request, _ = prepare(studio, monkeypatch)
    first = studio.shops[0]
    owner = studio.accounts["owner_a"][1]

    def logout():
        with db._engine.begin() as conn:
            conn.execute(text("UPDATE access_tokens SET revoked_at=clock_timestamp() WHERE user_id=:user"), {"user": owner})

    feed["during"] = logout
    answer = studio.client.post(route + "/license/confirm", headers=owner_headers(studio),
                                json={"assignment_id": str(request.scope.assignment_id)})
    assert answer.status_code == 401
    assert feed["seen"][-1]["request"]["purpose"] == "enrollment"
    with db.session_scope(tenant_id=first) as session:
        assert licenses.read_assignment(session, first, request.scope.assignment_id).confirmed_at is None
        assert session.scalar(text("SELECT count(*) FROM storefront_studio_decisions WHERE tenant_id=:tenant"),
                              {"tenant": first}) == 0


def test_onprem_slow_response_and_concurrent_publication_do_not_install_decision(studio, feed, monkeypatch):
    route, request, _ = prepare(studio, monkeypatch)
    confirm(studio, route, request)
    first = studio.shops[0]
    design = studio_design.initial_design(studio.product_ids[:1])
    revision = draft(studio, first, design).json()["draft_version"]
    state = publication(studio, first, revision)
    studio.clock.now = datetime.now(timezone.utc) + timedelta(seconds=1)
    assert refresh_onprem_release() == "confirmed"
    previous_sequence = feed["sequence"]
    studio.clock.now += timedelta(seconds=1)

    monkeypatch.setattr(delivery, "HTTP_DEADLINE", 0.35)
    feed["slow"] = True
    began = monotonic()
    assert refresh_onprem_release() == "unavailable"
    assert monotonic() - began < 1
    feed["slow"] = False
    monkeypatch.setattr(delivery, "HTTP_DEADLINE", 4)

    def switch_to_standard():
        with db.session_scope(tenant_id=first) as session:
            appearance.configuration_lock(session, first)
            appearance.publish_settings(session, first, studio.accounts["owner_a"][1], appearance.Appearance())

    feed["during"] = switch_to_standard
    assert refresh_onprem_release() == "unavailable"
    with db.session_scope(tenant_id=first) as session:
        assert appearance.read_state(session, first).published_version != state["published_version"]
        assert session.scalar(text("SELECT sequence FROM storefront_studio_decisions WHERE tenant_id=:tenant"),
                              {"tenant": first}) == previous_sequence


def test_registered_stores_create_and_refresh_independent_assignments(studio, feed, monkeypatch):
    first, second = studio.shops
    outside = "outside-" + uuid4().hex
    owner = studio.accounts["owner_a"][1]
    other = studio.accounts["owner_b"][1]
    monkeypatch.delenv("STUDIO_RELEASE_MTLS_SHOP_ID")
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_REGISTERED_STORES_ENABLED", "1")
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_REGISTERED_STORES", json.dumps(studio.shops))
    feed["allowed_stores"] = studio.shops
    with db._engine.begin() as conn:
        conn.execute(text("INSERT INTO tenants (id, name) VALUES (:shop, 'Test')"), {"shop": outside})
        conn.execute(text("INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:shop,:user,'owner')"),
                     {"shop": outside, "user": owner})
        conn.execute(text("UPDATE seller_memberships SET user_id=:new WHERE tenant_id=:shop AND user_id=:old"),
                     {"shop": second, "old": other, "new": owner})
    try:
        actor = owner_headers(studio)

        def start(shop, headers=actor):
            return studio.client.post(ROOT.format(shop) + "/license/start", headers=headers)

        def confirm_store(shop, assignment):
            return studio.client.post(ROOT.format(shop) + "/license/confirm", headers=actor,
                                      json={"assignment_id": assignment})

        assert start(outside).status_code == 404
        assert start(second, owner_headers(studio, "owner_b")).status_code == 403
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(start, (first, first)))
        assert [outcome.status_code for outcome in outcomes] == [201, 201]
        one = outcomes[0].json()
        assert one == outcomes[1].json()
        two = start(second).json()
        assert two["assignment_id"] != one["assignment_id"]
        assert confirm_store(second, one["assignment_id"]).status_code == 404
        feed["concurrent"] = True
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(confirm_store, first, one["assignment_id"]) for _ in range(2)]
            assert [future.result().status_code for future in futures] == [200, 200]
        feed["concurrent"] = False
        feed["unavailable_store"] = second
        assert confirm_store(second, two["assignment_id"]).status_code == 503
        assert refresh_onprem_release() == {"confirmed": 1, "unavailable": 1}
        feed["unavailable_store"] = None
        assert confirm_store(second, two["assignment_id"]).status_code == 200
        assert len({record["witness"]["owner_ref"] for record in feed["seen"]}) == 1
        assert refresh_onprem_release() == {"confirmed": 2}

        for shop, product in zip(studio.shops, studio.product_ids):
            saved = draft(studio, shop, studio_design.initial_design([product]))
            publication(studio, shop, saved.json()["draft_version"])
        studio.clock.now = datetime.now(timezone.utc) + timedelta(seconds=1)
        assert refresh_onprem_release() == {"confirmed": 2}
        assert all(studio.client.get(PUBLIC, headers={"X-Tenant-Id": shop}).json()["layout"] == "editorial"
                   for shop in studio.shops)
        with db._engine.begin() as conn:
            conn.execute(text("UPDATE seller_memberships SET user_id=:new WHERE tenant_id=:shop AND user_id=:old"),
                         {"shop": second, "old": owner, "new": other})
        assert refresh_onprem_release() == {"confirmed": 1, "unavailable": 1}
        assert studio.client.get(PUBLIC, headers={"X-Tenant-Id": first}).json()["layout"] == "editorial"
        assert studio.client.get(PUBLIC, headers={"X-Tenant-Id": second}).json()["layout"] == "standard"
        feed["decision"] = "revoked"
        studio.clock.now += timedelta(seconds=1)
        assert refresh_onprem_release() == {"revoked": 1, "unavailable": 1}
        assert all(studio.client.get(PUBLIC, headers={"X-Tenant-Id": shop}).json()["layout"] == "standard"
                   for shop in studio.shops)

        old = studio.client.get(PUBLIC, headers={"X-Tenant-Id": first}).json()
        replacement = start(first).json()
        assert replacement["assignment_id"] != one["assignment_id"]
        feed["decision"] = "confirmed"
        studio.clock.now += timedelta(seconds=1)
        assert confirm_store(first, replacement["assignment_id"]).status_code == 200
        assert refresh_onprem_release() == {"confirmed": 1, "unavailable": 1}
        assert feed["seen"][-1]["request"]["scope"]["assignment_id"] == replacement["assignment_id"]
        assert feed["seen"][-1]["request"]["purpose"] == "runtime"
        assert studio.client.get(PUBLIC, headers={"X-Tenant-Id": first}).json() == old
        current = studio.client.get(ROOT.format(first), headers=actor).json()
        replacement_design = {**current["draft"], "accent": "#DD6633"}
        revised = draft(studio, first, replacement_design, current["draft_version"]).json()["draft_version"]
        apublished = publication(studio, first, revised, old["version"])
        assert studio.client.get(PUBLIC, headers={"X-Tenant-Id": first}).json()["layout"] == "standard"
        studio.clock.now = max(studio.clock.now, datetime.now(timezone.utc)) + timedelta(seconds=1)
        assert refresh_onprem_release() == {"confirmed": 1, "unavailable": 1}
        shown = studio.client.get(PUBLIC, headers={"X-Tenant-Id": first}).json()
        assert shown["version"] == apublished["published_version"] and shown["studio_design"] == replacement_design
        latest = add_new_current_release(studio)
        assert refresh_onprem_release() == {"confirmed": 1, "unavailable": 1}
        assert feed["seen"][-1]["request"]["release_id"] == studio.pin["release_id"]
        assert start(first).status_code == 404
        state = studio.client.get(ROOT.format(first), headers=actor).json()
        assert state["current_release_version"] == latest and state["license"] is None
        assert state["publish_release_version"] == state["published_license"]["version"] == studio.pin["version"]
    finally:
        with db._engine.begin() as conn:
            conn.execute(text("DELETE FROM seller_memberships WHERE tenant_id=:shop"), {"shop": outside})
            conn.execute(text("DELETE FROM tenants WHERE id=:shop"), {"shop": outside})


@contextmanager
def enlarged_installation(studio, count):
    extra = {f"shop-{uuid4().hex}": f"product-{uuid4().hex}" for _ in range(count - len(studio.shops))}
    outside = "outside-" + uuid4().hex
    owner = studio.accounts["owner_a"][1]
    with db._engine.begin() as conn:
        conn.execute(text("UPDATE seller_memberships SET user_id=:owner WHERE tenant_id=:shop AND role='owner'"),
                     {"owner": owner, "shop": studio.shops[1]})
        for shop in (*extra, outside):
            conn.execute(text("INSERT INTO tenants (id, name) VALUES (:shop, 'Test')"), {"shop": shop})
            conn.execute(text("INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:shop,:user,'owner')"),
                         {"shop": shop, "user": owner})
        for shop, product in extra.items():
            conn.execute(text("INSERT INTO products (tenant_id, id, external_id, title) "
                              "VALUES (:shop,:product,:product,'Test product')"), {"shop": shop, "product": product})
    try:
        yield dict(zip(studio.shops, studio.product_ids)) | extra, outside
    finally:
        with db._engine.begin() as conn:
            for shop in (*extra, outside):
                for table in ("storefront_studio_designs", "storefront_studio_decisions", "storefront_studio_assignments",
                              "storefront_studio_drafts", "storefront_appearance_templates", "storefront_appearance",
                              "storefront_appearance_publications", "products", "seller_memberships"):
                    conn.execute(text(f"DELETE FROM {table} WHERE tenant_id=:shop"), {"shop": shop})
                conn.execute(text("DELETE FROM tenants WHERE id=:shop"), {"shop": shop})


@pytest.mark.parametrize(("count", "use_file"), [(5, False), (12, True)])
def test_registered_list_enrolls_and_revalidates_each_shop(studio, feed, monkeypatch, tmp_path, refresh_cursor,
                                                          count, use_file):
    monkeypatch.delenv("STUDIO_RELEASE_MTLS_SHOP_ID")
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_REGISTERED_STORES_ENABLED", "1")
    route = ROOT.format
    actor = owner_headers(studio)
    start = "/license/start"
    confirm_path = "/license/confirm"
    with enlarged_installation(studio, count) as (shops, outside):
        shop_ids = tuple(shops)

        def mount(registered):
            raw = json.dumps(registered)
            if use_file:
                path = tmp_path / f"stores-{len(registered)}.json"
                path.write_text(raw, encoding="utf-8")
                monkeypatch.setenv(delivery.STORES_KEY + "_FILE", str(path))
            else:
                monkeypatch.setenv(delivery.STORES_KEY, raw)
            feed.update(allowed_stores=registered, concurrent=True)

        mount(shop_ids[:4] if use_file else shop_ids)
        installation_id = licenses.trust_configuration().installation_id
        assert studio.client.post(route(outside) + start, headers=actor).status_code == 404
        assignments, designs, versions = {}, {}, {}
        for index, (shop, product) in enumerate(shops.items()):
            if use_file and index in {4, 5}:
                assert studio.client.post(route(shop) + start, headers=actor).status_code == 404
                assert refresh_onprem_release() == {"confirmed": index}
                mount(shop_ids[:5] if index == 4 else shop_ids)
                assert licenses.trust_configuration().installation_id == installation_id
            created = studio.client.post(route(shop) + start, headers=actor)
            assert created.status_code == 201
            assignments[shop] = created.json()
            payload = {"assignment_id": created.json()["assignment_id"]}
            assert studio.client.post(route(outside) + confirm_path, headers=actor, json=payload).status_code == 404
            assert studio.client.post(route(shop) + confirm_path, headers=actor, json=payload).status_code == 200
            designs[shop] = studio_design.initial_design([product])
            edited = draft(studio, shop, designs[shop]).json()["draft_version"]
            versions[shop] = publication(studio, shop, edited)["published_version"]
        first, *_, revoked, transferred = shops
        assert len({item["assignment_id"] for item in assignments.values()}) == count
        before = len(feed["seen"])
        repeated = {"assignment_id": assignments[first]["assignment_id"]}
        assert studio.client.post(route(first) + confirm_path, headers=actor, json=repeated).status_code == 200
        assert studio.client.post(route(transferred) + confirm_path, headers=actor, json=repeated).status_code == 404
        assert len(feed["seen"]) == before

        def display(shop):
            return studio.client.get(PUBLIC, headers={"X-Tenant-Id": shop}).json()

        waiting, proceed = Event(), Event()

        def hold_first_check():
            waiting.set()
            assert proceed.wait(3)

        feed["during"] = hold_first_check
        studio.clock.now = datetime.now(timezone.utc) + timedelta(seconds=1)
        with ThreadPoolExecutor(max_workers=1) as pool:
            refresh = pool.submit(refresh_onprem_release)
            try:
                assert waiting.wait(3)
                assert len(feed["seen"]) == before + 1
                assert db._engine.pool.checkedout() == 0
                assert studio.client.get(PUBLIC, headers={"X-Tenant-Id": first}).status_code == 200
            finally:
                proceed.set()
            assert refresh.result(timeout=12) == {"confirmed": count}
        feed["during"] = None
        assert {record["request"]["scope"]["store_id"] for record in feed["seen"][before:]} == set(shops)
        assert all(display(shop)["studio_design"] == designs[shop] for shop in shops)
        owner, other = (studio.accounts[name][1] for name in ("owner_a", "owner_b"))
        with db._engine.begin() as conn:
            conn.execute(text("UPDATE seller_memberships SET user_id=:other WHERE tenant_id=:shop AND user_id=:owner"),
                         {"shop": transferred, "owner": owner, "other": other})
        feed["decisions"] = {revoked: "revoked"}
        studio.clock.now += timedelta(seconds=1)
        assert refresh_onprem_release() == {"confirmed": count - 2, "revoked": 1, "unavailable": 1}
        assert all(display(shop)["layout"] == ("standard" if shop in {revoked, transferred} else "editorial")
                   for shop in shops)
        for affected, credentials in ((revoked, actor), (transferred, owner_headers(studio, "owner_b"))):
            state = studio.client.get(route(affected), headers=credentials).json()
            assert state["draft"] == designs[affected] and state["published_version"] == versions[affected]
            assert not state["can_publish"]


@pytest.mark.parametrize("value", ['[]', '["well","well"]', '[".."]', '[1]', '{"shop":1}', '[' * 1200])
def test_registered_list_rejects_empty_repeated_or_invalid_ids(monkeypatch, value):
    monkeypatch.setenv(delivery.STORES_KEY, value)
    with pytest.raises(ValueError):
        delivery.registered_stores()


def test_registered_list_is_compatible_and_rejects_conflicting_sources(monkeypatch, tmp_path):
    for count in range(1, 5):
        stores = [f"shop-{index}" for index in range(count)]
        monkeypatch.setenv(delivery.STORES_KEY, json.dumps(stores))
        assert delivery.registered_stores() == tuple(stores)
    path = tmp_path / "store-list"
    path.write_text(json.dumps(stores), encoding="utf-8")
    monkeypatch.setenv(delivery.STORES_KEY + "_FILE", str(path))
    with pytest.raises(ValueError):
        delivery.registered_stores()
    monkeypatch.delenv(delivery.STORES_KEY)
    assert delivery.registered_stores() == tuple(stores)


@pytest.fixture
def refresh_cursor(monkeypatch):
    counters = {}

    @contextmanager
    def redis_connection(*args, **kwargs):
        class Fixture:
            @contextmanager
            def pipeline(self):
                yield self

            @contextmanager
            def lock(self, key, *, timeout, blocking):
                assert key.endswith(":lock") and timeout > 0 and not blocking
                yield

            def incr(self, key):
                self.key = key
                counters[key] = counters.get(key, 0) + 1
                return self

            def expire(self, key, ttl):
                assert key == self.key and ttl > 0
                return self

            def execute(self):
                return counters[self.key], True

        yield Fixture()

    monkeypatch.setattr(studio_task.Redis, "from_url", redis_connection)


def test_registered_refresh_rotates_through_multiple_slots(monkeypatch, refresh_cursor):
    stores = tuple(f"shop-{index}" for index in range(57))
    observed = []
    clocks = []
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "on-prem")
    monkeypatch.setenv("STUDIO_DESIGN_ENABLED", "1")
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_ENABLED", "1")
    monkeypatch.setenv("STUDIO_RELEASE_MTLS_REGISTERED_STORES_ENABLED", "1")
    monkeypatch.setenv(delivery.STORES_KEY, json.dumps(stores))

    def observe(shop):
        observed.append(shop)
        if clocks:
            clocks[0] += 4
        return "confirmed"

    monkeypatch.setattr(studio_task, "_refresh", observe)
    monkeypatch.setattr(studio_task, "monotonic", lambda: clocks[0] if clocks else 0)
    for size in (16, 16, 16, 9):
        assert refresh_onprem_release() == {"confirmed": size}
    assert tuple(observed) == stores
    clocks.append(0)
    for offset in range(0, 16, 4):
        assert refresh_onprem_release() == {"confirmed": 4}
        assert tuple(observed[-4:]) == stores[offset:offset + 4]
