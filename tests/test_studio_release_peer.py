import json
import ssl
import subprocess
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from src.core import db
from src.core.services import studio_design, studio_release_peer as peer

from test_saas_connector_ownership import owners
from test_seller_memberships import seller_shops
from test_studio_design import PUBLIC, ROOT, add_new_current_release, draft, owner_headers, publication, signed, studio
from test_studio_release_secrets import install_file_sources

CALLBACK_PATH = "/internal/v1/extensions/release-owner-check"
CREDENTIAL = "synthetic-release-peer-token-for-test"
CALLBACK = "synthetic-release-core-callback-for-test"


@pytest.fixture
def https_release_hub(studio, monkeypatch, tmp_path):
    cert = tmp_path / "hub.crt"
    private = tmp_path / "hub.key"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
        "-keyout", str(private), "-out", str(cert),
    ], check=True, capture_output=True)
    state = {"ready": False, "fail": None, "seen": [], "refs": {}, "sequence": 0}
    monkeypatch.setenv("STUDIO_RELEASE_HTTPS_ENABLED", "1")
    monkeypatch.setenv("STUDIO_RELEASE_VERIFIER_TOKEN", CREDENTIAL)
    monkeypatch.setenv("STUDIO_RELEASE_OWNER_CALLBACK_TOKEN", CALLBACK)
    monkeypatch.setenv("STUDIO_RELEASE_OWNER_REF_KEY", "1" * 64)
    monkeypatch.setenv("STUDIO_RELEASE_VERIFIER_CA_FILE", str(cert))
    monkeypatch.setattr(peer, "_OUTAGE_COOLDOWN", 0)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            assert db._engine.pool.checkedout() == 0
            assert self.headers["Authorization"] == f"Bearer {CREDENTIAL}"
            assert self.headers["Cache-Control"] == "no-store"
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["seen"].append((self.path, body))
            reply = None
            if state["fail"]:
                code = state["fail"]
            elif self.path == peer.ENROLL and not state["ready"]:
                code = 404
            else:
                code, reply = self.decision(body)
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if reply:
                self.wfile.write(json.dumps(reply).encode())

        def decision(self, body):
            request = body.get("request")
            scope = request["scope"] if request else body["scope"]
            published_version = body.get("publication_version")
            purpose = "enrollment" if request else "publication" if published_version else "runtime"
            sha = peer.licenses.request_digest(peer.licenses.EnrollmentRequest.model_validate_json(
                json.dumps(request),
            )) if request else None
            witness = {key: body[key] for key in ("release_id", "asset_sha256")}
            witness.update(scope=scope, purpose=purpose, request_sha256=sha, publication_version=published_version)
            response = studio.client.post(CALLBACK_PATH, headers={"Authorization": f"Bearer {CALLBACK}"}, json=witness)
            if response.status_code != 200:
                return response.status_code, response.json()
            evidence = response.json()
            assert evidence["scope"] == scope and evidence["request_sha256"] == sha
            assert evidence["publication_version"] == published_version
            assert evidence["published"] == (purpose == "publication")
            assert set(evidence) == {"scope", "checked_at", "request_sha256", "publication_version", "published", "owner_ref"}
            state["refs"][scope["store_id"]] = evidence["owner_ref"]
            state["sequence"] += 1
            reply = signed(studio, scope, sequence=state["sequence"], display=evidence["published"], term=False)
            return 200, {"document": reply}

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, private)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        monkeypatch.setenv("STUDIO_RELEASE_VERIFIER_ORIGIN", f"https://127.0.0.1:{server.server_port}")
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield state
        finally:
            server.shutdown()
            thread.join(timeout=3)


@pytest.mark.parametrize("source", ["legacy", "file"])
def test_automatic_https_attach_requires_exact_owner_callback_and_published_version(
        studio, https_release_hub, monkeypatch, tmp_path, source, caplog):
    state = https_release_hub
    client, (first, _) = studio.client, studio.shops
    route = ROOT.format(first)
    headers = owner_headers(studio)
    public = {"Host": studio.hosts[0]}
    if source == "file":
        install_file_sources(monkeypatch, tmp_path, "STUDIO_RELEASE_VERIFIER_TOKEN",
                             "STUDIO_RELEASE_OWNER_CALLBACK_TOKEN", "STUDIO_RELEASE_OWNER_REF_KEY")
    design = studio_design.initial_design(studio.product_ids[:1])
    revision = draft(studio, first, design).json()["draft_version"]
    started = client.post(route + "/license/start", headers=headers)
    assert started.status_code == 201, started.text
    data = {"assignment_id": started.json()["assignment_id"]}
    assert client.post(route + "/license/confirm", headers=headers, json=data).status_code == 409
    state["ready"] = True
    result = client.post(route + "/license/confirm", headers=headers, json=data)
    assert result.status_code == 200 and result.json()["can_publish"], result.text
    assert "owner_ref" not in result.text
    assert "studio_design" not in client.get(PUBLIC, headers=public).json()
    assert client.post(route + "/license/confirm", headers=headers, json=data).status_code == 200
    assert len(state["seen"]) == 2

    request = state["seen"][1][1]
    callback_request = {"scope": request["request"]["scope"], "purpose": "enrollment", "request_sha256": "0"*64,
                        "publication_version": None, "release_id": request["release_id"], "asset_sha256": request["asset_sha256"]}
    assert client.post(CALLBACK_PATH, headers=headers, json=callback_request).status_code == 401
    assert client.post(CALLBACK_PATH, headers={"Authorization": f"Bearer {CALLBACK}"},
                       json=callback_request).status_code == 404

    exposed = publication(studio, first, revision)
    assert state["seen"][-1][1]["publication_version"] == exposed["published_version"]
    storefront = client.get(PUBLIC, headers=public)
    assert storefront.json()["studio_design"] == design
    assert "owner_ref" not in storefront.text
    assert storefront.headers["Cache-Control"] == "no-store"

    studio.clock.now += timedelta(seconds=61)
    state["fail"] = 503
    publication(studio, first, revision, exposed["published_version"], status=503)
    assert client.get(PUBLIC, headers=public).json()["studio_design"] == design
    state["fail"] = 404
    assert client.get(PUBLIC, headers=public).json()["layout"] == "standard"
    state["fail"] = 503
    assert client.get(PUBLIC, headers=public).json()["layout"] == "standard"
    studio.clock.now += timedelta(seconds=1)
    state["fail"] = None
    assert client.get(PUBLIC, headers=public).json()["studio_design"] == design
    callback_request["request_sha256"] = peer.licenses.request_digest(
        peer.licenses.EnrollmentRequest.model_validate_json(json.dumps(request["request"])),
    )
    studio.clock.now += timedelta(minutes=15)
    expired = client.post(CALLBACK_PATH, headers={"Authorization": f"Bearer {CALLBACK}"}, json=callback_request)
    assert expired.status_code == 410 and expired.json() == {"detail": {"code": "release_enrollment_expired"}}
    monkeypatch.setenv("STUDIO_RELEASE_OWNER_CALLBACK_TOKEN", CREDENTIAL)
    assert client.get(PUBLIC, headers=public).json()["layout"] == "standard"
    assert CALLBACK not in caplog.text and CREDENTIAL not in caplog.text


def test_saas_restore_refreshes_exact_pinned_history_after_reset(studio, https_release_hub):
    hub = https_release_hub
    hub["ready"] = True
    shop = studio.shops[0]
    client, route, headers = studio.client, ROOT.format(shop), owner_headers(studio)
    assignment = client.post(route + "/license/start", headers=headers).json()["assignment_id"]
    confirmation = client.post(route + "/license/confirm", headers=headers, json={"assignment_id": assignment})
    assert confirmation.status_code == 200 and confirmation.json()["can_publish"]
    document = studio_design.initial_design(studio.product_ids[:1])
    revision = draft(studio, shop, document).json()["draft_version"]
    saved = publication(studio, shop, revision)["published_version"]
    latest = add_new_current_release(studio)
    active = client.get(route, headers=headers).json()
    assert active["current_release_version"] == latest and active["license"] is None
    assert active["published_license"]["version"] == studio.pin["version"]
    reset = client.post(route + "/restore", headers=headers, json={
        "target_version": None, "expected_published_version": saved, "confirmed": True,
    }).json()["published_version"]
    studio.clock.now += timedelta(seconds=61)

    state = client.get(route, headers=headers).json()
    assert state["published_license"] is None and state["license"] is None and state["publish_release_version"] is None
    assert any(row["version"] == saved and row["can_restore"] for row in state["history"])
    assert hub["seen"][-1][1]["release_id"] == studio.pin["release_id"]
    assert hub["seen"][-1][1]["scope"]["assignment_id"] == assignment
    restored = client.post(route + "/restore", headers=headers, json={
        "target_version": saved, "expected_published_version": reset, "confirmed": True,
    })
    assert restored.status_code == 200 and restored.json()["published"] == document
    assert hub["seen"][-1][1]["publication_version"] == restored.json()["published_version"]
