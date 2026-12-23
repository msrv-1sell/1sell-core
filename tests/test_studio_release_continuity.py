import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient
from sqlalchemy import text
from test_saas_connector_ownership import owners
from test_seller_memberships import seller_shops
from test_studio_design import PUBLIC, ROOT, add_new_current_release, draft, owner_headers, publication, studio
from test_studio_release_onprem import confirm, feed, prepare
from test_studio_release_secrets import install_file_sources

from src.core import db
from src.core.app import create_app
from src.core.services import studio_design
from src.core.services import studio_release as licenses
from src.core.services import studio_release_continuity as continuity
from src.core.tasks.studio_release import refresh_onprem_release


def encode(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=")


def decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def token(key, payload):
    unsigned = continuity.PREFIX + b"." + encode(licenses.wire.canonical_json(payload))
    signed = key.sign(unsigned, padding.PKCS1v15(), hashes.SHA256())
    return (unsigned + b"." + encode(signed)).decode("ascii")


@pytest.fixture
def final_release(studio, feed, monkeypatch, tmp_path):
    install_file_sources(monkeypatch, tmp_path, "STUDIO_RELEASE_MTLS_OWNER_REF_KEY")
    route, request, _ = prepare(studio, monkeypatch)
    confirm(studio, route, request)
    first = studio.shops[0]
    design = studio_design.initial_design(studio.product_ids[:1])
    revision = draft(studio, first, design).json()["draft_version"]
    saved = publication(studio, first, revision)
    studio.clock.now = datetime.now(timezone.utc) + timedelta(seconds=1)

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = tmp_path / "continuity.pem"
    pub.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    policy = tmp_path / "vendor.json"
    seller = {"seller_id": 41, "repo_id": 57, "github_repository_id": 4790}
    policy.write_bytes(licenses.wire.canonical_json(seller))
    storage = tmp_path / "final"
    storage.mkdir(mode=0o700)
    monkeypatch.setenv("STUDIO_RELEASE_CONTINUITY_ENABLED", "1")
    monkeypatch.setenv("STUDIO_RELEASE_CONTINUITY_PUBLIC_KEY_FILE", str(pub))
    monkeypatch.setenv("STUDIO_RELEASE_CONTINUITY_TRUST_FILE", str(policy))
    monkeypatch.setenv("STUDIO_RELEASE_CONTINUITY_STATE_DIR", str(storage))

    files = continuity.export_proof(first, studio.pin["version"])
    prefix, body, signature = files["proof"].split(".")
    cert = x509.load_pem_x509_certificate(continuity._file("STUDIO_RELEASE_MTLS_CERT_FILE", 128 * 1024))
    cert.public_key().verify(decode(signature), f"{prefix}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    proof = json.loads(decode(body))
    assert proof["publication_version"] == saved["published_version"]
    assert prefix == continuity.PROOF_PREFIX.decode()
    assert proof["online_sha256"] == hashlib.sha256(files["online_decision"].encode()).hexdigest()
    permitted = {name: proof[name] for name in (
        "scope", "publication_version", "publisher_id", "owner_ref",
        "release_id", "asset_id", "version", "asset_sha256",
    )}
    permitted.update(seller, schema="onesell.studio-continuity.v1", purchase_kind="perpetual",
                     anchor={"sequence": proof["online_sequence"], "sha256": proof["online_sha256"]},
                     sequence=proof["online_sequence"] + 2, purchase_id=324, invoice_sha256="b" * 64,
                     issued_at=licenses.wire.stamp(studio.clock.now))
    return key, permitted, design, saved


def test_final_continuity_has_no_automatic_fallback_and_preserves_owned_offline_edits(studio, feed, final_release, monkeypatch):
    key, permit, original, saved = final_release
    shop, other = studio.shops
    version = studio.pin["version"]
    public = {"X-Tenant-Id": shop}
    route = ROOT.format(shop)
    flags = "STUDIO_RELEASE_CONTINUITY_ENABLED"
    feed["status"] = 503
    studio.clock.now += timedelta(days=2)
    assert studio.client.get(PUBLIC, headers=public).json()["layout"] == "standard"
    assert refresh_onprem_release() == "unavailable"
    assert studio.client.get(PUBLIC, headers=public).json()["layout"] == "standard"

    document = token(key, permit)
    for replacement in (
        {"seller_id": 14}, {"repo_id": 99}, {"github_repository_id": 1}, {"asset_id": 2323},
        {"asset_sha256": "c" * 64}, {"version": "8.0.0"}, {"publisher_id": "claim"}, {"purchase_kind": "term"},
        {"publication_version": str(uuid4())}, {"owner_ref": "c" * 64},
        {"scope": {**permit["scope"], "installation_id": str(uuid4())}},
        {"scope": {**permit["scope"], "store_id": other}},
        {"scope": {**permit["scope"], "assignment_id": str(uuid4())}},
        {"scope": {**permit["scope"], "owner_revision": permit["scope"]["owner_revision"] + 1}},
        {"scope": {**permit["scope"], "profile": "saas-release-v1", "installation_id": None}},
    ):
        with pytest.raises(ValueError):
            continuity.install(shop, version, token(key, {**permit, **replacement}))
    with pytest.raises(ValueError):
        continuity.install(other, version, document)
    with pytest.raises(licenses.exceptions.InvalidSignature):
        continuity.install(shop, version, token(studio.key, permit))
    monkeypatch.setenv(flags, "0")
    with pytest.raises(ValueError):
        continuity.install(shop, version, document)
    monkeypatch.setenv(flags, "1")
    continuity.install(shop, version, document)
    continuity.install(shop, version, document)
    with pytest.raises(ValueError, match="Older Studio"):
        continuity.install(shop, version, token(key, {**permit, "sequence": permit["sequence"] - 1}))

    restarted = TestClient(create_app())
    assert restarted.get(PUBLIC, headers=public).json()["studio_design"] == original
    with monkeypatch.context() as conflict:
        conflict.setenv("STUDIO_RELEASE_MTLS_OWNER_REF_KEY", "a" * 64)
        assert restarted.get(PUBLIC, headers=public).json()["layout"] == "standard"
    assert restarted.get(PUBLIC, headers={"X-Tenant-Id": other}).json()["layout"] == "standard"
    assert restarted.post(route + "/license/start", headers=owner_headers(studio)).status_code == 409
    state = restarted.get(route, headers=owner_headers(studio)).json()
    assert state["can_publish"] is True and state["can_attach_license"] is False
    assert state["license"]["source"] == "continuity"
    assert state["license"]["confirmation_expires_at"] is None
    new_release = add_new_current_release(studio)
    state = restarted.get(route, headers=owner_headers(studio)).json()
    assert state["published_license"]["source"] == "continuity"
    assert state["current_release_version"] == new_release and state["license"] is None
    assert state["publish_release_version"] == version
    assert restarted.post(route + "/license/start", headers=owner_headers(studio)).status_code == 409
    revised = {**original, "accent": "#AA6633"}
    next_draft = draft(studio, shop, revised, state["draft_version"]).json()["draft_version"]
    updated = publication(studio, shop, next_draft, saved["published_version"])
    assert updated["published_version"] != saved["published_version"]
    assert restarted.get(PUBLIC, headers=public).json()["studio_design"] == revised
    assert restarted.post(route + "/publish", headers=owner_headers(studio, "active"), json={
        "draft_version": next_draft, "expected_published_version": updated["published_version"], "confirmed": True,
    }).status_code == 403
    reset = restarted.post(route + "/restore", headers=owner_headers(studio), json={
        "confirmed": True, "target_version": None, "expected_published_version": updated["published_version"],
    }).json()
    assert not reset["can_publish"] and reset["license"] is None and reset["published_license"] is None
    assert any(row["version"] == saved["published_version"] and row["can_restore"] for row in reset["history"])
    restored = restarted.post(route + "/restore", headers=owner_headers(studio), json={
        "confirmed": True, "target_version": saved["published_version"], "expected_published_version": reset["published_version"],
    })
    assert restored.status_code == 200 and restored.json()["published"] == original
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "saas")
    assert restarted.get(PUBLIC, headers={"Host": studio.hosts[0]}).json()["layout"] == "standard"


@pytest.mark.parametrize("later", ["revoked", "confirmed", "ownership"])
def test_final_continuity_loses_authority_after_a_later_observation(studio, feed, final_release, later):
    key, permit, _, saved = final_release
    shop = studio.shops[0]
    public = {"X-Tenant-Id": shop}
    document = token(key, permit)
    continuity.install(shop, studio.pin["version"], document)
    assert studio.client.get(PUBLIC, headers=public).json()["layout"] == "editorial"
    studio.clock.now += timedelta(seconds=2)
    if later == "ownership":
        owner, other = (studio.accounts[name][1] for name in ("owner_a", "owner_b"))
        with db._engine.begin() as conn:
            for was, becomes in ((owner, other), (other, owner)):
                conn.execute(text("UPDATE seller_memberships SET user_id=:new WHERE tenant_id=:shop AND user_id=:old"),
                             {"shop": shop, "old": was, "new": becomes})
    else:
        feed["decision"] = later
        assert refresh_onprem_release() == later
    with pytest.raises(ValueError):
        continuity.install(shop, studio.pin["version"], document)
    studio.clock.now += timedelta(days=2)
    view = studio.client.get(PUBLIC, headers=public).json()
    assert view["layout"] == "standard" and view["version"] == saved["published_version"]
