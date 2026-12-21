from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
from uuid import uuid4
import json

from sqlalchemy import text

from src.core.api import auth
from src.core.api.sale_terms import SaleTermsRepository, ShopSaleSettings
from src.core.db import session_scope
from src.core.repositories.access_tokens import AccessTokensRepository
from test_agent_checkout import checkout
from test_saas_legal import assert_error
from test_saas_legal_controls import store_policy
from test_saas_order_checkout import ORDERS, order_body, storefront
from test_sale_terms_acceptance import configured_sale


INTERNAL = "/internal/v1/storefront"
RESULT = INTERNAL + "/checkout-result"
ADMISSION = INTERNAL + "/checkout-admission"
GUEST = "X-Guest-Order-Session"


def test_guest_retry_requires_owned_live_session_and_caps_result_fields(storefront, monkeypatch):
    client, tenant, offer, host, foreign, integration, _ = storefront
    with session_scope(tenant_id=tenant) as session:
        terms = SaleTermsRepository(session, tenant).publish(ShopSaleSettings.model_validate(configured_sale()), None)
    body = {**order_body(offer), "guest_email": "checkout-fixture@example.com", "guest_phone": "+70000000000",
            "sale_terms_acceptance": {"version": terms.version}, "fulfillment_method": "pickup"}
    key = {**host, "Idempotency-Key": "synthetic-order"}
    correct = {**key, GUEST: token_urlsafe(32)}
    initial = client.post(ORDERS, headers=correct, json=body)
    assert initial.status_code == 201, initial.text
    order_id = initial.json()["id"]
    assert initial.headers[GUEST] == correct[GUEST]
    assert client.get(ADMISSION, headers=host).json() == {"allowed": True}

    monkeypatch.setenv("SAAS_LEGAL_MODE", "required")
    monkeypatch.delenv("SAAS_LEGAL_STORES", raising=False)
    denied = client.get(ADMISSION, headers=host)
    assert denied.json() == {"allowed": False} and denied.headers["cache-control"] == "private, no-store"
    for wrong in (key, {**key, GUEST: token_urlsafe(32)}, {**key, GUEST: "wrong"}):
        replay = client.post(ORDERS, headers=wrong, json=body)
        assert replay.status_code == 409 and GUEST not in replay.headers
        assert order_id not in replay.text and body["guest_email"] not in replay.text
        assert_error(client.get(RESULT, headers=wrong), 404, "checkout_result_not_found")
    assert_error(client.get(RESULT, headers={**correct, **foreign, "X-Tenant-Id": tenant}), 404, "checkout_result_not_found")
    assert_error(client.get(RESULT, headers={**correct, **integration}), 404, "checkout_result_not_found")
    absent = client.get(RESULT, headers={**correct, "Idempotency-Key": "no-such-operation"})
    assert_error(absent, 404, "checkout_result_not_found")
    assert absent.headers["cache-control"] == "private, no-store"
    found = client.get(RESULT, headers=correct)
    assert found.status_code == 200 and found.headers["X-Sale-Terms-Version"] == terms.version
    assert found.headers["cache-control"] == "private, no-store" and GUEST not in found.headers
    assert found.json() == {k: initial.json()[k] for k in ("id", "status", "channel", "total", "currency", "created_at", "items")}
    repeat = client.post(ORDERS, headers=correct, json=body)
    assert repeat.status_code == 201 and repeat.headers[GUEST] == correct[GUEST]
    assert repeat.json()["guest_email"] is None and repeat.json()["guest_phone"] is None
    assert_error(client.post(ORDERS, headers={**correct, "Idempotency-Key": "unused"}, json=body),
                 403, "store_legal_unavailable")

    monkeypatch.setenv("SAAS_LEGAL_STORES", json.dumps({tenant: store_policy()}))
    assert client.get(ADMISSION, headers=host).json() == {"allowed": True}
    with session_scope(tenant_id=tenant) as session:
        assert session.scalar(text("SELECT count(*) FROM orders WHERE tenant_id=:tenant"), {"tenant": tenant}) == 1
        session.execute(text("UPDATE agent_stock_reservations SET guest_session_expires_at=now() WHERE order_id=:id"),
                        {"id": order_id})
    assert_error(client.get(RESULT, headers=correct), 404, "checkout_result_not_found")
    assert client.post(ORDERS, headers=correct, json=body).status_code == 409
    public = client.get("/openapi.json").json()["paths"]
    assert ADMISSION not in public and RESULT not in public


def test_legacy_guest_links_are_closed_without_changing_records(storefront, monkeypatch):
    client, tenant, offer, host, _, integration, _ = storefront
    email = "guest-link-fixture@example.com"
    initial = client.post(ORDERS, headers=host, json={**order_body(offer), "guest_email": email})
    assert initial.status_code == 201
    order_id = initial.json()["id"]
    base = f"/api/v1/guest-orders/{order_id}"
    credentials = {**host, **integration}
    body = {"order_id": order_id, "email": email}
    issued = client.post(base + "/access-link", headers=credentials, json=body)
    assert issued.status_code == 200, issued.text
    token = issued.json()["access_token"]
    try:
        assert client.get(base, headers=credentials, params={"token": token}).status_code == 200
        assert client.post(base + "/verify-access", headers=credentials, json={"access_token": token}).status_code == 200
        monkeypatch.setenv("SAAS_LEGAL_MODE", "required")
        monkeypatch.setenv("SAAS_LEGAL_STORES", json.dumps({tenant: store_policy()}))
        for path, data in ((base, body), (base, {**body, "email": "foreign@example.com"}),
                           ("/api/v1/guest-orders/nonexistent", body)):
            assert_error(client.post(path + "/access-link", headers=credentials, json=data), 403,
                         "guest_order_link_unavailable")
        for path, key in ((base, token), (base, "invalid"), ("/api/v1/guest-orders/nonexistent", token)):
            assert_error(client.get(path, headers=credentials, params={"token": key}), 403, "guest_order_link_unavailable")
            assert_error(client.post(path + "/verify-access", headers=credentials, json={"access_token": key}),
                         403, "guest_order_link_unavailable")
        guest_order = client.get(f"{ORDERS}/{order_id}/checkout/payment", headers={**host, GUEST: initial.headers[GUEST]})
        assert guest_order.status_code == 200 and guest_order.json()["order_id"] == order_id
        with session_scope(tenant_id=tenant) as session:
            row = session.execute(text("SELECT used_at, expires_at > now() FROM guest_order_access WHERE order_id=:order"),
                                  {"order": order_id}).one()
            assert tuple(row) == (None, True)
        monkeypatch.setenv("SAAS_LEGAL_MODE", "pilot")
        assert client.get(base, headers=credentials, params={"token": token}).status_code == 200
    finally:
        with session_scope(tenant_id=tenant) as session:
            session.execute(text("DELETE FROM guest_order_access WHERE order_id=:order"), {"order": order_id})


def test_blocked_store_otp_is_only_for_confirmed_prior_owner(storefront, monkeypatch):
    client, tenant, offer, host, foreign, _, _ = storefront
    fixture = uuid4().hex
    email, unconfirmed, stranger = (f"{kind}-{fixture}@example.com" for kind in ("buyer", "unconfirmed", "stranger"))
    token = token_urlsafe(32)
    with session_scope(tenant_id=tenant) as session:
        for address, confirmed in ((email, True), (unconfirmed, False), (stranger, True)):
            user_id = session.scalar(text("INSERT INTO users (email, is_confirmed) VALUES (:email, :confirmed) RETURNING id"),
                                     {"email": address, "confirmed": confirmed})
            if address == email:
                AccessTokensRepository(session).create(user_id, token, datetime.now(timezone.utc) + timedelta(minutes=5))
            if address == unconfirmed:
                session.execute(text("""
                    INSERT INTO orders (id, tenant_id, user_id, channel, status)
                    VALUES (:order, :tenant, :buyer, 'web', 'new')
                """), {"order": f"unconfirmed-{fixture}", "tenant": tenant, "buyer": str(user_id)})
    buyer = {**host, "Authorization": f"Bearer {token}", "Idempotency-Key": "owned-legacy"}
    created = client.post(ORDERS, headers=buyer, json=order_body(offer))
    assert created.status_code == 201, created.text
    order_id = created.json()["id"]
    assert client.post(INTERNAL + "/login-code", headers=host, json={"email": email}).status_code == 404
    monkeypatch.setenv("SAAS_LEGAL_MODE", "required")
    monkeypatch.delenv("SAAS_LEGAL_STORES", raising=False)
    monkeypatch.setenv("AUTH_MODE", "otp")
    monkeypatch.setattr(auth.secrets, "randbelow", lambda _: 45)
    sent = []
    monkeypatch.setattr(auth, "_send_otp_email_sync", lambda *_: sent.append(True))
    login_code, login = INTERNAL + "/login-code", INTERNAL + "/login"
    try:
        missing = f"missing-{fixture}@example.com"
        assert client.post("/api/v1/auth/signup", headers=host, json={"email": email}).json() == {"status": "ok"}
        assert sent == []
        for address, site in ((unconfirmed, host), (missing, host), (stranger, host), (email, foreign), (email, host), (email, host)):
            response = client.post(login_code, headers=site, json={"email": address})
            assert response.status_code == 202 and response.json() == {"status": "accepted"}
            assert response.headers["cache-control"] == "private, no-store"
        assert sent == [True]
        code = {"email": email, "otp_code": "0045"}
        assert client.post(login, headers=foreign, json=code).status_code == 401
        assert client.post("/api/v1/auth/login", headers=host, json=code).status_code == 401
        assert client.post(login, headers=host, json={**code, "otp_code": "1111"}).status_code == 401
        signed_in = client.post(login, headers=host, json=code)
        assert signed_in.status_code == 200, signed_in.text
        assert client.post(login, headers=host, json=code).status_code == 401
        recovered = {**buyer, "Authorization": f"Bearer {signed_in.json()['access_token']}"}
        assert client.get(f"{ORDERS}/{order_id}", headers=recovered).status_code == 200
        assert client.get(RESULT, headers=recovered).json()["id"] == order_id
        assert client.get(RESULT, headers={**recovered, **foreign}).status_code == 404
        assert client.get(f"{ORDERS}/{order_id}", headers={**recovered, **foreign}).status_code == 404
        assert client.post(login_code, headers=host, json={"email": email}).status_code == 202
        for _ in range(3):
            assert client.post(login, headers=host, json={**code, "otp_code": "1111"}).status_code == 401
        assert client.post(login, headers=host, json=code).status_code == 401
        with session_scope(tenant_id=tenant) as session:
            session.execute(text("UPDATE email_otps SET created_at=now()-interval '2 minutes' WHERE email=:email"),
                            {"email": email})
        assert client.post(login_code, headers=host, json={"email": email}).status_code == 202
        with session_scope(tenant_id=tenant) as session:
            assert session.scalar(text("SELECT count(*) FROM users WHERE email=:email"), {"email": missing}) == 0
            assert not session.scalar(text("SELECT is_confirmed FROM users WHERE email=:email"), {"email": unconfirmed})
            assert session.scalar(text("SELECT count(*) FROM email_outbox WHERE to_email=:email"), {"email": email}) == 3
            session.execute(text("UPDATE email_otps SET expires_at=now() WHERE email=:email"), {"email": email})
        assert client.post(login, headers=host, json=code).status_code == 401
    finally:
        with session_scope(tenant_id=tenant) as session:
            session.execute(text("DELETE FROM users WHERE email IN (:buyer, :stranger, :unconfirmed)"),
                            {"buyer": email, "stranger": stranger, "unconfirmed": unconfirmed})
