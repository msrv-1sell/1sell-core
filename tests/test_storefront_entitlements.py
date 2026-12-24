import base64
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import text

from src.core.app import create_app
from src.core.db import session_scope
from src.core.media_config import media_config
from src.core.services import storefront_catalog as catalog, storefront_entitlements as rights


NOW = 1_797_491_100
INSTALLATION = "11111111-1111-4111-8111-111111111111"


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def sha256(value):
    return hashlib.sha256(value).hexdigest()


def b64u(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=")


def sign(private_key, payload):
    if isinstance(payload, dict):
        payload = canonical(payload)
    signed = b"1sell-storefront-v1." + b64u(payload)
    signature = private_key.sign(signed, padding.PKCS1v15(), hashes.SHA256())
    return signed + b"." + b64u(signature)


@pytest.fixture
def offline(monkeypatch, tmp_path):
    directory = tmp_path / "trusted"
    directory.mkdir(mode=0o700)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = tmp_path / "public.pem"
    public.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    public.chmod(0o644)
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "on-prem")
    monkeypatch.setenv("STOREFRONT_ENTITLEMENTS_STATE_DIR", str(directory))
    monkeypatch.setenv("STOREFRONT_ENTITLEMENTS_PUBLIC_KEY_FILE", str(public))
    monkeypatch.setenv("STOREFRONT_ENTITLEMENTS_PUBLISHER_ID", "studio-demo")
    monkeypatch.setenv("STOREFRONT_ENTITLEMENTS_INSTALLATION_ID", INSTALLATION)
    monkeypatch.delenv("STOREFRONT_ENTITLEMENTS_CARD_FILE", raising=False)
    clock = SimpleNamespace(now=NOW)
    monkeypatch.setattr(rights, "time", SimpleNamespace(time=lambda: clock.now))
    card = next(item for item in catalog.snapshot()["items"] if item["id"] == "studio-pro")
    claims = {
        "license_id": str(uuid4()), "publisher_id": "studio-demo", "installation_id": INSTALLATION,
        "tenant_id": "fixture-shop", "purchase_id": 71, "storefront_id": "studio-pro",
        "storefront_version": "1.0.0", "storefront_sha256": sha256(canonical(card)),
        "status": "active", "sequence": 1, "issued_at": NOW - 10, "valid_until": NOW + 100,
        "expires_at": NOW + 86400 * 30,
    }
    assert rights.initialize() == "initialized"
    assert rights.initialize() == "unchanged"
    return SimpleNamespace(key=key, card=card, claims=claims, state=directory / rights.STATE_FILE, clock=clock)


def test_import_makes_one_exact_tenant_and_purchase_selectable(offline):
    data = offline
    assert not rights.allows("fixture-shop", data.card)
    doc = sign(data.key, data.claims)
    assert rights.import_document(doc) == "imported"
    initial = data.state.read_bytes()
    assert rights.import_document(doc) == "unchanged"
    assert data.state.read_bytes() == initial
    assert rights.allows("fixture-shop", data.card)
    assert not rights.allows("other-shop", data.card)
    assert not rights.allows("fixture-shop", {**data.card, "version": "1.1.0"})
    assert not rights.allows("fixture-shop", {**data.card, "preset": {**data.card["preset"], "accent": "#000000"}})
    for change in ({"tenant_id": "other-shop"}, {"tenant_id": "other-shop", "license_id": str(uuid4())},
                   {"tenant_id": "other-shop", "purchase_id": 82}):
        with pytest.raises(rights.EntitlementError):
            rights.import_document(sign(data.key, {**data.claims, **change}))
    data.clock.now = data.claims["valid_until"]
    assert not rights.allows("fixture-shop", data.card)
    with pytest.raises(rights.EntitlementError):
        rights.import_document(doc)


def test_preview_publisher_label_keeps_exact_legacy_rights(offline, tmp_path, monkeypatch):
    legacy = {**offline.card, "publisher": "Studio Demo"}
    assert offline.card["publisher"] == "ООО «Манжела»"
    claims = {**offline.claims, "storefront_sha256": sha256(canonical(legacy))}
    assert rights.import_document(sign(offline.key, claims)) == "imported"
    assert rights.allows("fixture-shop", offline.card)
    assert not rights.allows("fixture-shop", {**offline.card, "name": {"ru": "Другая", "en": "Different"}})
    old_card = tmp_path / "old-card.json"
    old_card.write_bytes(canonical(legacy))
    monkeypatch.setenv("STOREFRONT_ENTITLEMENTS_CARD_FILE", str(old_card))
    assert catalog.installed_commercial_card() == offline.card
    assert rights.allows("fixture-shop", catalog.installed_commercial_card())


def test_rejects_bad_signatures_scope_canonical_json_and_lifetimes(offline):
    data = offline
    originals = data.state.read_bytes()
    variants = [
        {"publisher_id": "foreign"}, {"installation_id": str(uuid4())}, {"storefront_id": "independent-demo"},
        {"storefront_version": "9.0.0"}, {"storefront_sha256": "0" * 64}, {"sequence": True},
        {"sequence": 0}, {"purchase_id": True}, {"issued_at": NOW + 1}, {"issued_at": NOW - 86401},
        {"valid_until": NOW}, {"expires_at": NOW}, {"valid_until": data.claims["expires_at"] + 1},
        {"source": "not-a-supported-field"}, {"license_id": data.claims["license_id"].upper()},
    ]
    for override in variants:
        with pytest.raises(ValueError):
            rights.import_document(sign(data.key, {**data.claims, **override}))
    with pytest.raises(ValueError):
        rights.import_document(sign(data.key, json.dumps(data.claims).encode("utf-8")))
    duplicate = canonical(data.claims).replace(b'{"expires_at":', b'{"sequence":1,"expires_at":', 1)
    with pytest.raises(ValueError):
        rights.import_document(sign(data.key, duplicate))
    forged = sign(rsa.generate_private_key(public_exponent=65537, key_size=2048), data.claims)
    with pytest.raises(InvalidSignature):
        rights.import_document(forged)
    with pytest.raises(ValueError):
        rights.import_document(sign(data.key, data.claims) + b"=")
    assert data.state.read_bytes() == originals


def test_monotonic_update_expiry_and_terminal_refund(offline, monkeypatch, tmp_path):
    data = offline
    active = sign(data.key, data.claims)
    rights.import_document(active)
    for override in ({"expires_at": data.claims["expires_at"] + 100}, {"purchase_id": 72},
                     {"license_id": str(uuid4())}, {"sequence": 1}):
        with pytest.raises(ValueError):
            rights.import_document(sign(data.key, {**data.claims, "sequence": 2, "issued_at": NOW, **override}))
    newer_card = {**data.card, "version": "1.1.0"}
    upgrade = {**data.claims, "sequence": 2, "issued_at": NOW,
               "storefront_version": "1.1.0", "storefront_sha256": sha256(canonical(newer_card))}
    with pytest.raises(ValueError):
        rights.import_document(sign(data.key, upgrade))
    package = tmp_path / "card.json"
    package.write_bytes(canonical(newer_card))
    package.chmod(0o644)
    monkeypatch.setenv("STOREFRONT_ENTITLEMENTS_CARD_FILE", str(package))
    assert rights.import_document(sign(data.key, upgrade)) == "imported"
    assert rights.allows("fixture-shop", newer_card)
    assert not rights.allows("fixture-shop", data.card)
    with pytest.raises(ValueError):
        rights.import_document(active)

    package.unlink()
    revoked = sign(data.key, {**upgrade, "sequence": 3, "status": "revoked"})
    assert rights.import_document(revoked) == "imported"
    assert rights.import_document(revoked) == "unchanged"
    package.write_bytes(canonical(newer_card))
    package.chmod(0o644)
    assert not rights.allows("fixture-shop", newer_card)
    with pytest.raises(rights.EntitlementError, match="revoked"):
        rights.import_document(sign(data.key, {**upgrade, "sequence": 4}))
    invalid_state = json.loads(data.state.read_bytes())
    del invalid_state["records"]
    data.state.write_bytes(canonical(invalid_state))
    assert not rights.allows("fixture-shop", newer_card)
    with pytest.raises(ValueError):
        rights.import_document(sign(data.key, {**upgrade, "sequence": 4}))
    data.state.unlink()
    assert not rights.allows("fixture-shop", newer_card)
    with pytest.raises(FileNotFoundError):
        rights.initialize()


def test_installed_card_rejects_unsafe_data_identity_and_digest(offline, monkeypatch, tmp_path):
    data = offline
    file = tmp_path / "card.json"
    file.touch(mode=0o600)
    monkeypatch.setenv("STOREFRONT_ENTITLEMENTS_CARD_FILE", str(file))
    for edit in ({"url": "https://example.test"}, {"kind": "standalone", "preset": None},
                 {"publisher": "Other studio"}, {"id": "atelier-paper"}, {"compatibility": "appearance-v2"},
                 {"preset": {**data.card["preset"], "accent": "#000000"}}):
        file.write_bytes(canonical({**data.card, **edit}))
        assert catalog.installed_commercial_card() is None
        assert catalog.selectable_preset("studio-pro", "1.0.0", tenant_id="fixture-shop") is None
    good = {**data.card, "version": "1.1.0"}
    file.write_bytes(canonical(good))
    assert catalog.installed_commercial_card() == good
    file.chmod(0o666)
    assert catalog.installed_commercial_card() is None


def test_concurrent_refresh_cannot_overwrite_committed_revocation(offline):
    data = offline
    rights.import_document(sign(data.key, data.claims))
    refresh = sign(data.key, {**data.claims, "sequence": 2, "issued_at": NOW})
    revoke = sign(data.key, {**data.claims, "sequence": 3, "issued_at": NOW, "status": "revoked"})

    def install(document):
        try:
            return rights.import_document(document)
        except rights.EntitlementError:
            return "rejected"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(install, (refresh, revoke)))
    assert results[1] == "imported"
    assert not rights.allows("fixture-shop", data.card)


def provision(client, label, request):
    email = f"fixture-{uuid4().hex}@example.com"
    signup = client.post("/api/v1/auth/register", json={"email": email, "password": "synthetic-entry"})
    assert signup.status_code == 200
    tenant = f"{label}-{uuid4().hex}"

    def cleanup():
        with session_scope(tenant_id=tenant) as session:
            session.execute(text("DELETE FROM order_items WHERE tenant_id = :tenant"), {"tenant": tenant})
            session.execute(text("DELETE FROM orders WHERE tenant_id = :tenant"), {"tenant": tenant})
            session.execute(text("DELETE FROM stocks WHERE offer_id = :offer"), {"offer": tenant})
            session.execute(text("DELETE FROM prices WHERE offer_id = :offer"), {"offer": tenant})
            session.execute(text("DELETE FROM offers WHERE id = :offer"), {"offer": tenant})
            session.execute(text("DELETE FROM products WHERE tenant_id = :tenant"), {"tenant": tenant})
            session.execute(text("DELETE FROM tenants WHERE id = :tenant"), {"tenant": tenant})
            session.execute(text("DELETE FROM users WHERE email = :email"), {"email": email})

    request.addfinalizer(cleanup)
    with session_scope(tenant_id=tenant) as session:
        session.execute(text("INSERT INTO tenants (id, name) VALUES (:tenant, :tenant)"), {"tenant": tenant})
        session.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role)
            SELECT :tenant, id, 'owner' FROM users WHERE email = :email
        """), {"tenant": tenant, "email": email})
    return tenant, {"Authorization": f"Bearer {signup.json()['access_token']}"}


def test_http_access_catalog_writes_and_public_fallback(offline, monkeypatch, tmp_path, request):
    data = offline
    monkeypatch.setenv("AUTH_MODE", "password")
    monkeypatch.setenv("API_KEYS", "")
    monkeypatch.setattr(media_config, "local_path", str(tmp_path / "media"))
    with TestClient(create_app()) as client:
        tenant, owner = provision(client, "shop-a", request)
        other, visitor = provision(client, "shop-b", request)
        public_headers = {"X-Tenant-Id": tenant}
        a = f"/api/v1/seller/shops/{tenant}"
        b = f"/api/v1/seller/shops/{other}"
        path = a + "/appearance"
        pair = {"storefront_id": "studio-pro", "storefront_version": "1.0.0"}

        tools = client.get(a + "/access", headers=owner)
        assert tools.status_code == 200
        assert tools.json()["extension_compatibility"] == {
            "core": "0.1.47", "connector_api": "1", "appearance": "appearance-v1",
        }
        assert "appearance.write" in tools.json()["operations"]
        assert client.get(a + "/access", headers=visitor).status_code == 403
        assert client.get(a + "/access").status_code == 401

        def card(headers=owner, path=path):
            listing = client.get(path + "/storefronts", headers=headers)
            assert listing.status_code == 200 and listing.headers["Cache-Control"] == "no-store"
            items = listing.json()["items"]
            assert "selectable" not in next(item for item in items if item["kind"] == "standalone")
            return next(item for item in items if item["id"] == "studio-pro")

        def save(version, settings, status=200):
            result = client.put(path + "/draft", headers=owner,
                                json={"expected_draft_version": version, "settings": settings})
            assert result.status_code == status, result.text
            return result.json()

        def publish(version, expected, status=200):
            result = client.post(path + "/publish", headers=owner, json={
                "draft_version": version, "expected_published_version": expected, "confirmed": True,
            })
            assert result.status_code == status, result.text
            return result.json()

        def appearance():
            return client.get("/api/v1/meta/appearance", headers=public_headers).json()

        assert card() == {**data.card, "selectable": False}
        assert client.get(path + "/storefronts", headers=visitor).status_code == 403
        save(None, {**pair, "selectable": True}, 422)
        assert save(None, pair, 422)["error"]["code"] == "appearance_storefront_unavailable"
        claims = {**data.claims, "tenant_id": tenant}
        rights.import_document(sign(data.key, claims))
        assert card() == {**data.card, "selectable": True}
        assert card(visitor, b + "/appearance") == {**data.card, "selectable": False}
        draft = save(None, {**pair, "brand": "Fixture shop", "navigation": [{"label": "Catalog", "target": "catalog"}]})
        assert draft["draft"]["accent"] == "#4338ca"
        state = publish(draft["draft_version"], None)
        revision = state["published_version"]
        assert appearance()["layout"] == "editorial"
        assert client.get("/api/v1/meta/appearance", headers={"X-Tenant-Id": other}).json()["layout"] == "standard"

        previous = appearance()
        data.clock.now = claims["valid_until"]
        assert card()["selectable"] is False
        assert appearance() == {**previous, "layout": "standard"}
        data.clock.now = NOW
        assert appearance() == previous
        stored = data.state.read_bytes()
        data.state.write_bytes(b"broken")
        assert card()["selectable"] is False
        assert appearance() == {**previous, "layout": "standard"}
        data.state.write_bytes(stored)
        rights.import_document(sign(data.key, {**claims, "sequence": 2, "status": "revoked"}))
        assert appearance() == {**previous, "layout": "standard"}
        assert save(draft["draft_version"], {"brand": "Without an explicit pair"}, 422)["error"]["code"] == (
            "appearance_storefront_unavailable"
        )
        publish(draft["draft_version"], revision, 422)
        restore = client.post(path + "/restore", headers=owner, json={
            "expected_published_version": revision, "target_version": revision, "confirmed": True,
        })
        assert restore.status_code == 422
        photo = BytesIO()
        Image.new("RGB", (4, 4), "blue").save(photo, format="PNG")
        upload = client.post(path + "/draft/image", headers=owner,
                             data={"kind": "cover_url", "expected_draft_version": draft["draft_version"]},
                             files={"photo": ("cover.png", photo.getvalue(), "image/png")})
        assert upload.status_code == 422
        assert not list((tmp_path / "media").rglob("*"))
        assert appearance()["settings"] == previous["settings"]
        assert appearance()["version"] == revision

        batches = {
            "products": {"id": tenant, "external_id": tenant, "title": "Synthetic item"},
            "offers": {"id": tenant, "product_id": tenant, "sku": tenant},
            "prices": {"offer_id": tenant, "price_type": "regular", "amount": 12.5, "currency": "RUB"},
            "stocks": {"offer_id": tenant, "warehouse_id": "main", "qty": 2},
        }
        for kind, body in batches.items():
            reply = client.post(f"/api/v1/{kind}:batch", headers=public_headers, json=[body])
            assert reply.status_code == 200 and reply.json()["succeeded"] == 1
        assert client.get("/api/v1/catalog/products", headers=public_headers).status_code == 200
        order = client.post("/api/v1/orders", headers=public_headers, json={"items": [{"offer_id": tenant, "qty": 1}]})
        assert order.status_code == 201 and order.json()["total"] == 12.5

        free = save(draft["draft_version"], {**pair, "storefront_id": "starter-basic"})
        publish(free["draft_version"], revision)
        assert appearance()["settings"]["brand"] == "Fixture shop"
        assert appearance()["layout"] == "standard"
        monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "saas")
        assert card() == data.card
        monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "on-prem")
        monkeypatch.delenv("STOREFRONT_ENTITLEMENTS_STATE_DIR")
        assert card() == data.card
