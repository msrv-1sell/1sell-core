from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
import json

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from src.core.api import auth, seller_onboarding
from src.core.db import session_scope
from src.core.repositories.email_otps import EmailOtpsRepository
from src.core.services import saas_legal
from test_payment_reconciliation import runtime_role
from test_saas_self_service import account, saas, shop


BASE = "/api/v1/seller/onboarding"
DOCS = ("offer", "processing", "tariffs", "privacy", "ai")


def manifest(user_id, slug):
    return {"approved": True, "version": "TEST-LEGAL-A", "approval_ref": "TEST-APPROVAL",
            "documents": {kind: {"url": f"https://example.test/approved/a/{kind}", "sha256": "a" * 64}
                          for kind in DOCS},
            "admissions": [{"user_id": user_id, "slug": slug, "hostname": f"{slug}.example.test",
                            "party": "Тестовая организация",
                            "authority_ref": "TEST-PRIVATE-AUTHORITY", "store_policy_ref": "TEST-STORE-POLICY",
                            "data_route_ref": "TEST-ROUTE", "allowed_features": ["self_service_free"],
                            "appendices": [{"reference": "TEST-PRIVATE-APPENDIX", "sha256": "b" * 64}]}]}


def set_manifest(monkeypatch, configuration):
    monkeypatch.setenv("SAAS_LEGAL_MANIFEST", json.dumps(configuration, ensure_ascii=False))


def user_id(saas, label):
    with session_scope(tenant_id="") as session:
        return session.scalar(text("SELECT id FROM users WHERE email=:email"),
                              {"email": f"{label}-{saas[1]}@example.com"})


@pytest.fixture
def legal_saas(saas, monkeypatch):
    client, identifier, _, mail_tenant = saas
    owner, foreign = account(saas, "legal-owner"), account(saas, "legal-foreign")
    owner_id = user_id(saas, "legal-owner")
    slug = "legal-" + identifier
    configuration = manifest(owner_id, slug)
    monkeypatch.setenv("SAAS_LEGAL_MODE", "required")
    # A leading zero is part of the six-digit challenge.
    monkeypatch.setattr(saas_legal.secrets, "randbelow", lambda _: 1234)
    set_manifest(monkeypatch, configuration)
    try:
        yield client, owner, foreign, owner_id, slug, mail_tenant, configuration
    finally:
        with session_scope(tenant_id="") as session:
            session.execute(text("DELETE FROM seller_legal_receipts WHERE user_id=:user"), {"user": owner_id})


def status(client, auth):
    response = client.get(BASE + "/legal", headers=auth)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    return response.json()


def acceptance(info):
    return {"legal": {"version": info["version"], "sha256": info["sha256"],
                      "accept_offer": True, "accept_processing": True}}


def assert_error(response, status_code, code):
    assert response.status_code == status_code and response.json()["error"]["code"] == code, response.text


def test_required_legal_admission_cannot_claim_studio_license_hostname(legal_saas, monkeypatch):
    client, owner, _, owner_id, _, mail_tenant, configuration = legal_saas
    label = "studio-lic-" + "0a" * 16
    hostname = label + ".1sell.ru"
    monkeypatch.setenv("SAAS_SELF_SERVICE_DOMAIN", "1sell.ru")
    configuration["admissions"][0].update(slug=label, hostname=hostname)
    set_manifest(monkeypatch, configuration)
    approval = saas_legal.approved_snapshot(owner_id)
    legal = acceptance(saas_legal.display_fields(approval))
    assert status(client, owner)["eligible"] is False
    assert_error(client.post(BASE + "/code", headers=owner, json=legal), 403, "seller_legal_unavailable")
    data = {**legal, "name": "Fixture shop", "slug": label, "code": "001234"}
    assert_error(client.post(BASE + "/shop", headers=owner, json=data),
                 409, "seller_shop_address_unavailable")
    with session_scope(tenant_id=mail_tenant) as session:
        assert session.scalar(text("SELECT count(*) FROM email_outbox WHERE template=:template"),
                              {"template": saas_legal.OTP_PURPOSE}) == 0
        assert session.scalar(text("SELECT count(*) FROM tenants WHERE storefront_hostname=:hostname"),
                              {"hostname": hostname}) == 0
    with session_scope(tenant_id="") as session:
        session.execute(text("""
            UPDATE tenants SET name=:name, storefront_hostname=:hostname, self_service_owner_id=:owner WHERE id=:shop
        """), {"name": data["name"], "hostname": hostname, "owner": owner_id, "shop": mail_tenant})
    assert_error(client.post(BASE + "/shop", headers=owner, json=data), 409, "seller_shop_address_unavailable")


def test_required_legal_scope_stale_nonce_and_atomic_concurrent_receipt(legal_saas, runtime_role, monkeypatch):
    client, owner, foreign, owner_id, slug, mail_tenant, configuration = legal_saas
    assert client.get(BASE + "/legal").status_code == 401
    assert status(client, foreign) == dict(required=True, eligible=False, version=None, sha256=None, slug=None, hostname=None,
                                           party=None, documents=None, receipt=None)
    initial = status(client, owner)
    assert initial["eligible"] and initial["slug"] == slug and set(initial["documents"]) == set(DOCS)
    assert "TEST-PRIVATE" not in json.dumps(initial)
    data = {"name": "Тестовый магазин", "slug": slug, "code": "001234"}
    legal_a = acceptance(initial)
    assert_error(client.post(BASE + "/code", headers=foreign, json=legal_a), 403, "seller_legal_unavailable")
    assert_error(client.post(BASE + "/shop", headers=foreign, json={**data, **legal_a}), 403, "seller_legal_unavailable")
    assert_error(client.post(BASE + "/shop", headers=owner, json={**data, "slug": "other-shop", **legal_a}),
                 403, "seller_legal_unavailable")
    assert_error(client.post(BASE + "/code", headers=owner), 422, "seller_legal_confirmation_required")
    assert_error(client.post(BASE + "/shop", headers=owner, json=data), 422, "seller_legal_confirmation_required")
    for bad in (False, "true", 1, None):
        invalid = {"legal": {**legal_a["legal"], "accept_processing": bad}}
        assert client.post(BASE + "/code", headers=owner, json=invalid).status_code == 422
        assert client.post(BASE + "/shop", headers=owner, json={**data, **invalid}).status_code == 422
    with session_scope(tenant_id=mail_tenant) as session:
        email = session.scalar(text("SELECT email FROM users WHERE id=:id"), {"id": owner_id})
        EmailOtpsRepository(session).create(email, "1234", datetime(2030, 1, 1, tzinfo=timezone.utc))
    assert_error(client.post(BASE + "/shop", headers=owner, json={**data, **legal_a, "code": "1234"}),
                 422, "seller_verification_code_invalid")
    reply = client.post(BASE + "/code", headers=owner, json=legal_a)
    assert reply.status_code == 202 and reply.json() == {"status": "queued"}
    assert client.post(BASE + "/code", headers=owner, json=legal_a).status_code == 429
    with session_scope(tenant_id=mail_tenant) as session:
        queued = session.execute(text("SELECT template, body, payload FROM email_outbox WHERE tenant_id=:tenant"),
                                 {"tenant": mail_tenant}).one()
        assert queued.template == saas_legal.OTP_PURPOSE and "001234" in queued.body and queued.payload == {}

    newer = deepcopy(configuration)
    newer["version"] = "TEST-LEGAL-B"
    newer["documents"]["offer"] = {"url": "https://example.test/approved/b/offer", "sha256": "c" * 64}
    set_manifest(monkeypatch, newer)
    legal_b = acceptance(status(client, owner))
    assert_error(client.post(BASE + "/shop", headers=owner, json={**data, **legal_a}), 409, "seller_legal_changed")
    assert_error(client.post(BASE + "/shop", headers=owner, json={**data, **legal_b}), 422, "seller_verification_code_invalid")
    with session_scope(tenant_id=mail_tenant) as session:
        saas_legal.set_actor(session, owner_id)
        session.execute(text("UPDATE seller_legal_challenges SET created_at=now() - interval '2 minutes'"))
    assert client.post(BASE + "/code", headers=owner, json=legal_b).status_code == 202
    assert_error(client.post(BASE + "/shop", headers=owner, json={**data, **legal_b}), 422, "seller_verification_code_invalid")
    data.update(legal_b, code="001235")

    def fail_record(*args):
        record(*args)
        raise HTTPException(503, detail="synthetic rollback")

    record = saas_legal.record_receipt
    with monkeypatch.context() as patch:
        patch.setattr(seller_onboarding.saas_legal, "record_receipt", fail_record)
        assert client.post(BASE + "/shop", headers=owner, json=data).status_code == 503
    assert status(client, owner)["eligible"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: client.post(BASE + "/shop", headers=owner, json=data), range(2)))
    assert [reply.status_code for reply in responses] == [201, 201]
    assert responses[0].json() == responses[1].json()
    tenant = responses[0].json()["tenant_id"]
    monkeypatch.delenv("SAAS_LEGAL_MANIFEST")
    receipt = status(client, owner)["receipt"]
    assert set(receipt) == {"tenant_id", "version", "sha256", "accepted_at", "slug", "hostname", "party", "documents"}
    assert receipt["tenant_id"] == tenant and receipt["version"] == "TEST-LEGAL-B"
    assert receipt["sha256"] == legal_b["legal"]["sha256"] and receipt["accepted_at"].endswith("Z")
    assert status(client, foreign)["receipt"] is None
    assert client.post(BASE + "/shop", headers=owner, json=data).json() == responses[0].json()
    assert "TEST-PRIVATE" not in json.dumps(receipt) and "001235" not in json.dumps(receipt)

    with session_scope(tenant_id=tenant) as session:
        assert session.scalar(text("SELECT count(*) FROM seller_legal_receipts")) == 0
        saas_legal.set_actor(session, owner_id)
        assert session.execute(text("SELECT accept_offer, accept_processing FROM seller_legal_receipts")).one() == (True, True)
        assert session.execute(text("UPDATE seller_legal_receipts SET accepted_at=now()")).rowcount == 0
        assert session.execute(text("DELETE FROM seller_legal_receipts")).rowcount == 0
        assert session.scalar(text("SELECT count(*) FROM seller_legal_challenges")) == 0
        with pytest.raises(IntegrityError), session.begin_nested():
            session.execute(text("DELETE FROM tenants WHERE id=:id"), {"id": tenant})
        session.execute(text("UPDATE seller_memberships SET role='staff' WHERE tenant_id=:id"), {"id": tenant})
    assert status(client, owner)["receipt"] is None


@pytest.mark.parametrize("bad", ["draft1", "draft2", "unapproved", "bad_url", "duplicate", "unknown_mode"])
def test_legal_manifest_fails_closed(legal_saas, monkeypatch, bad):
    client, owner, _, _, slug, _, configuration = legal_saas
    if bad == "unknown_mode":
        monkeypatch.setenv("SAAS_LEGAL_MODE", "typo")
    elif bad in {"draft1", "draft2"}:
        configuration["version"] = f"ru-2026-12-15.{bad[-1]}"
    elif bad == "unapproved":
        configuration["approved"] = False
    elif bad == "bad_url":
        configuration["documents"]["offer"]["url"] = "https://example.test/offer?token=synthetic"
    else:
        configuration["admissions"] *= 2
    set_manifest(monkeypatch, configuration)
    assert status(client, owner)["eligible"] is False
    assert_error(client.post(BASE + "/code", headers=owner), 403, "seller_legal_unavailable")
    assert_error(client.post(BASE + "/shop", headers=owner, json={"name": "Тест", "slug": slug, "code": "001234"}),
                 403, "seller_legal_unavailable")


def test_pilot_shop_survives_required_without_fabricated_receipt(saas, monkeypatch):
    client = saas[0]
    owner = account(saas, "pilot-owner")
    monkeypatch.setenv("SAAS_LEGAL_MODE", "pilot")
    assert status(client, owner)["required"] is False
    created = shop(saas, "pilot-shop", owner)
    monkeypatch.setenv("SAAS_LEGAL_MODE", "required")
    assert status(client, owner)["receipt"] is None
    assert client.get("/api/v1/seller/shops", headers=owner).json()[0]["tenant_id"] == created["tenant_id"]
    monkeypatch.setattr(auth, "_send_otp_email_sync", lambda *_: None)
    monkeypatch.setenv("AUTH_MODE", "otp+password")
    email = f"pilot-owner-{saas[1]}@example.com"
    assert client.post("/internal/v1/seller/login-code", json={"email": email}).json() == {"status": "accepted"}
    login = client.post("/internal/v1/seller/login", json={"email": email, "otp_code": "1234"})
    assert login.status_code == 200 and login.json()["access_token"]


def test_legal_challenge_cannot_move_to_another_base_domain(legal_saas, monkeypatch):
    client, owner, _, owner_id, slug, mail_tenant, configuration = legal_saas
    original = status(client, owner)
    assert original["hostname"] == f"{slug}.example.test"
    original_acceptance = acceptance(original)
    assert client.post(BASE + "/code", headers=owner, json=original_acceptance).status_code == 202
    data = {"name": "Тест", "slug": slug, "code": "001234"}
    monkeypatch.setenv("SAAS_SELF_SERVICE_DOMAIN", "another.test")
    assert not status(client, owner)["eligible"]
    assert_error(client.post(BASE + "/shop", headers=owner, json={**data, **original_acceptance}),
                 403, "seller_legal_unavailable")

    configuration["admissions"][0]["hostname"] = f"{slug.upper()}.ANOTHER.TEST."
    set_manifest(monkeypatch, configuration)
    moved = status(client, owner)
    assert moved["hostname"] == f"{slug}.another.test" and moved["sha256"] != original["sha256"]
    assert_error(client.post(BASE + "/shop", headers=owner, json={**data, **original_acceptance}),
                 409, "seller_legal_changed")
    assert_error(client.post(BASE + "/shop", headers=owner, json={**data, **acceptance(moved)}),
                 422, "seller_verification_code_invalid")
    monkeypatch.setenv("SAAS_SELF_SERVICE_DOMAIN", "example.test")
    configuration["admissions"][0]["hostname"] = f"{slug}.example.test"
    set_manifest(monkeypatch, configuration)
    with session_scope(tenant_id=mail_tenant) as session:
        saas_legal.set_actor(session, owner_id)
        session.execute(text("UPDATE seller_legal_challenges SET expires_at=now() - interval '1 minute' WHERE user_id=:id"),
                        {"id": owner_id})
    assert_error(client.post(BASE + "/shop", headers=owner, json={**data, **original_acceptance}),
                 422, "seller_verification_code_invalid")
