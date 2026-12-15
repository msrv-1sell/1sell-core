from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hmac
import json
from uuid import uuid4

import pytest
from sqlalchemy import text

from src.core.api import auth
from src.core.db import session_scope
from src.core.repositories.access_tokens import AccessTokensRepository
from src.core.repositories.refresh_tokens import RefreshTokensRepository
from test_agent_checkout import checkout
from test_payment_reconciliation import runtime_role
from test_saas_legal import assert_error
from test_saas_legal_controls import store_policy
from test_saas_order_checkout import storefront
from test_saas_self_service import account, saas, shop
from test_seller_agent_access import mcp, seller_stores


AUTH = "/api/v1/auth"
LOGIN_CODE = "/internal/v1/seller/login-code"
SELLER_LOGIN = "/internal/v1/seller/login"
ADDRESSES = "/api/v1/account/addresses"


def set_store_decisions(monkeypatch, decisions):
    monkeypatch.setenv("SAAS_LEGAL_MODE", "required")
    monkeypatch.setenv("SAAS_LEGAL_STORES", json.dumps(decisions))


def otp_messages(email, *, tenant_id=None):
    with session_scope(tenant_id=tenant_id) as session:
        return session.scalars(text("""
            SELECT payload->>'code' FROM email_outbox
            WHERE to_email=:email AND template='signup_verification' AND payload->>'code' IS NOT NULL
            ORDER BY id
        """), {"email": email}).all()


def test_first_sign_in_uses_current_registration_code(saas, monkeypatch):
    client, ident, zone, mail_tenant = saas
    first = account(saas, "owner")
    second = shop(saas, "test-shop", first)
    host = {"Host": f"static-{ident}.{zone}"}
    other = {"Host": second["hostname"]}
    monkeypatch.setenv("AUTH_MODE", "otp+password")
    monkeypatch.setenv("ENV", "production")
    monkeypatch.setattr(auth, "_send_otp_email_sync", lambda *_: None)
    email = f"test-registration-{ident}@example.com"
    password = "test-password-fixture"
    identity = {"email": email, "password": password}
    assert client.post(AUTH + "/signup", headers=host, json=identity).status_code == 200
    old_code, = otp_messages(email)
    with session_scope() as session:
        user_id = session.scalar(text("SELECT id FROM users WHERE email=:email"), {"email": email})
        old_refresh = uuid4().hex
        old_access = uuid4().hex
        AccessTokensRepository(session).create(user_id, old_access, datetime.now(timezone.utc) + timedelta(minutes=5))
        RefreshTokensRepository(session).create(user_id, old_refresh, uuid4().hex,
                                                datetime.now(timezone.utc) + timedelta(minutes=5))
    set_store_decisions(monkeypatch, {})
    assert client.post(AUTH + "/confirm", headers=host, json={"email": email, "code": old_code}).status_code == 403
    assert client.post(AUTH + "/login", headers=host, json=identity).status_code == 401
    assert client.post(AUTH + "/login", headers=host, json={"email": email, "otp_code": old_code}).status_code == 401
    assert client.post(AUTH + "/refresh", headers=host, json={"refresh_token": old_refresh}).status_code == 401
    assert client.post(AUTH + "/reset/request", headers=host, json={"email": email}).json() == {"status": "ok"}
    with session_scope() as session:
        assert session.scalar(text("SELECT NOT is_confirmed FROM users WHERE id=:id"), {"id": user_id})
        assert session.scalar(text("SELECT count(*) FROM password_resets WHERE user_id=:id"), {"id": user_id}) == 0
        session.execute(text("UPDATE email_otps SET created_at=now()-interval '2 minutes' WHERE email=:email"), {"email": email})

    decisions = {mail_tenant: store_policy(), second["tenant_id"]: store_policy()}
    set_store_decisions(monkeypatch, decisions)
    assert client.post(AUTH + "/login", headers=host, json={"email": email, "otp_code": old_code}).status_code == 401
    assert client.post(AUTH + "/signup", headers=host, json={"email": email}).json() == {"status": "ok"}
    body = {"email": email, "otp_code": otp_messages(email)[-1]}
    assert client.post(AUTH + "/login", headers=other, json=body).status_code == 401
    decisions[mail_tenant]["policy"]["version"] = "TEST-VERSION-NEXT"
    set_store_decisions(monkeypatch, decisions)
    assert client.post(AUTH + "/login", headers=host, json=body).status_code == 401
    decisions[mail_tenant]["policy"]["version"] = store_policy()["policy"]["version"]
    set_store_decisions(monkeypatch, decisions)
    response = client.post(AUTH + "/login", headers=host, json=body)
    assert response.status_code == 200
    assert client.post(AUTH + "/login", headers=host, json=body).status_code == 401
    token = response.json()
    headers = {**host, "Authorization": f"Bearer {token['access_token']}"}
    assert client.get(AUTH + "/me", headers=headers).json()["is_confirmed"] is True
    assert client.get(AUTH + "/me", headers={**host, "Authorization": f"Bearer {old_access}"}).status_code == 401
    assert client.post(AUTH + "/refresh", headers=host, json={"refresh_token": old_refresh}).status_code == 401
    assert client.post(ADDRESSES, headers=headers, json={"display": "Test address", "country": "RU"}).status_code == 201
    refreshed = client.post(AUTH + "/refresh", headers=host, json={"refresh_token": token["refresh_token"]})
    assert refreshed.status_code == 200
    assert client.get(AUTH + "/me", headers={**host, "Authorization": "Bearer " + refreshed.json()["access_token"]}).status_code == 200
    assert client.post(AUTH + "/refresh", headers=host, json={"refresh_token": token["refresh_token"]}).status_code == 401


def test_confirm_then_login_requires_a_separate_code(saas, monkeypatch):
    client, ident, zone, mail_tenant = saas
    host = {"Host": f"static-{ident}.{zone}"}
    email = f"test-buyer-{ident}@example.com"
    monkeypatch.setenv("AUTH_MODE", "otp")
    monkeypatch.setattr(auth, "_send_otp_email_sync", lambda *_: None)
    codes = iter((234, 567))
    monkeypatch.setattr(auth.secrets, "randbelow", lambda _: next(codes))
    set_store_decisions(monkeypatch, {mail_tenant: store_policy()})
    assert client.post(AUTH + "/signup", headers=host, json={"email": email}).json() == {"status": "ok"}
    first, = otp_messages(email)
    confirmed = client.post(AUTH + "/confirm", headers=host, json={"email": email, "code": first})
    assert confirmed.json() == {"status": "confirmed"}
    assert client.post(AUTH + "/login", headers=host, json={"email": email, "otp_code": first}).status_code == 401
    assert client.post(AUTH + "/signup", headers=host, json={"email": email}).json() == {"status": "ok"}
    second = otp_messages(email)[-1]
    login = client.post(AUTH + "/login", headers=host, json={"email": email, "otp_code": second})
    assert login.status_code == 200 and second != first
    bearer = {**host, "Authorization": "Bearer " + login.json()["access_token"]}
    assert client.get("/api/v1/seller/shops", headers=bearer).json() == []


@pytest.mark.parametrize("mode", ["saas", "on-prem"])
def test_first_otp_login_in_pilot_keeps_confirmed_session(saas, monkeypatch, mode):
    client, ident, zone, _ = saas
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", mode)
    monkeypatch.setenv("AUTH_MODE", "otp")
    monkeypatch.setenv("ENV", "production")
    monkeypatch.setenv("API_KEYS", "fixture-integration:readwrite")
    monkeypatch.setattr(auth, "_send_otp_email_sync", lambda *_: None)
    host = {"Host": f"static-{ident}.{zone}"}
    email = f"compatibility-{ident}@example.com"
    assert client.post(AUTH + "/signup", headers=host, json={"email": email}).status_code == 200
    code, = otp_messages(email)
    signed_in = client.post(AUTH + "/login", headers=host, json={"email": email, "otp_code": code})
    assert signed_in.status_code == 200
    headers = {**host, "Authorization": "Bearer " + signed_in.json()["access_token"]}
    assert client.get(AUTH + "/me", headers=headers).json()["is_confirmed"] is True
    addresses = client.get(ADDRESSES, headers=headers)
    assert addresses.status_code == 200 and addresses.json() == []
    assert addresses.headers["Cache-Control"] == "private, no-store"
    assert client.post(LOGIN_CODE, json={"email": email}).status_code == 404
    assert client.post(SELLER_LOGIN, json={"email": email, "otp_code": code}).status_code == 404


def test_seller_login_code_is_private_to_confirmed_active_members(saas, runtime_role, monkeypatch):
    client, ident, zone, mail_tenant = saas
    seller = account(saas, "login-owner")
    current = shop(saas, "login-shop", seller)
    account(saas, "login-revoked")
    account(saas, "login-buyer")
    email = f"login-owner-{ident}@example.com"
    pending = f"login-pending-{ident}@example.com"
    revoked = f"login-revoked-{ident}@example.com"
    with session_scope(tenant_id=current["tenant_id"]) as session:
        session.execute(text("INSERT INTO users (email, is_confirmed) VALUES (:email, false)"), {"email": pending})
        session.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role, revoked_at)
            SELECT :tenant, id, 'staff', CASE WHEN email=:revoked THEN now() END FROM users
            WHERE email IN (:revoked, :pending)
        """), {"tenant": current["tenant_id"], "pending": pending, "revoked": revoked})
        session.execute(text("DELETE FROM email_otps WHERE email=:email"), {"email": email})
    set_store_decisions(monkeypatch, {})
    monkeypatch.setenv("AUTH_MODE", "otp+password")
    monkeypatch.setenv("EXPOSE_CONFIRM_CODE", "1")
    sent = []
    monkeypatch.setattr(auth, "_send_otp_email_sync", lambda _, tenant: sent.append(tenant))
    codes = iter((123, 456))
    monkeypatch.setattr(auth.secrets, "randbelow", lambda _: next(codes))

    def request_code(recipient):
        response = client.post(LOGIN_CODE, json={"email": recipient})
        assert response.status_code == 202
        assert response.json() == {"status": "accepted"}
        assert response.headers["Cache-Control"] == "no-store"

    assert {LOGIN_CODE, SELLER_LOGIN}.isdisjoint(client.get("/openapi.json").json()["paths"])
    for recipient in (pending, revoked, f"login-buyer-{ident}@example.com", f"login-absent-{ident}@example.com"):
        request_code(recipient)
        assert otp_messages(recipient, tenant_id=mail_tenant) == []
    assert sent == []
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(request_code, [email, email]))
    assert sent == [mail_tenant]
    code, = otp_messages(email, tenant_id=mail_tenant)
    assert code == "0123"
    with session_scope(tenant_id=mail_tenant) as session:
        assert session.scalar(text("""
            SELECT subject FROM email_outbox WHERE to_email=:email AND payload->>'code' IS NOT NULL
        """), {"email": email}) == "Код для входа"
    host = {"Host": f"static-{ident}.{zone}"}
    assert client.post(AUTH + "/confirm", json={"email": email, "code": code}, headers=host).json() == {"status": "invalid"}
    credentials = {"email": email, "otp_code": code}
    assert client.post(AUTH + "/login", json=credentials, headers=host).status_code == 401
    monkeypatch.setenv("SAAS_LEGAL_MODE", "pilot")
    assert client.post(SELLER_LOGIN, json=credentials).status_code == 404
    monkeypatch.setenv("SAAS_LEGAL_MODE", "required")
    login = client.post(SELLER_LOGIN, json=credentials)
    assert login.status_code == 200 and login.headers["Cache-Control"] == "no-store"
    assert client.post(SELLER_LOGIN, json=credentials).status_code == 401
    bearer = {"Authorization": "Bearer " + login.json()["access_token"]}
    assert client.get("/api/v1/seller/shops", headers=bearer).json()[0]["tenant_id"] == current["tenant_id"]
    assert client.get(f"/api/v1/seller/shops/{current['tenant_id']}/orders/export", headers=bearer).status_code == 200
    request_code(email)
    assert sent == [mail_tenant, mail_tenant]
    with session_scope(tenant_id=current["tenant_id"]) as session:
        session.execute(text("UPDATE tenants SET enabled=false WHERE id=:tenant"),
                        {"tenant": current["tenant_id"]})
    assert client.post(SELLER_LOGIN, json={"email": email, "otp_code": "0456"}).status_code == 401
    monkeypatch.setenv("AUTH_MODE", "password")
    request_code(email)
    assert sent == [mail_tenant, mail_tenant]
    assert client.post(LOGIN_CODE, json={"email": email, "password": "fixture"}).status_code == 422
    assert client.post(SELLER_LOGIN, json={"email": email, "password": "fixture"}).status_code == 422


def test_seller_delegation_follows_admission_but_keeps_local_reports(seller_stores, saas, monkeypatch):
    client, tenant, other, owner, _, _, _ = seller_stores
    base = f"/api/v1/seller/shops/{tenant}"
    assistant = base + "/assistant"
    grants = assistant + "/mcp-grants"
    invitee = account(saas, "invitee")
    email = f"invitee-{saas[1]}@example.com"
    invitation = client.post(base + "/invitations", headers=owner, json={"email": email}).json()
    assert client.put(assistant, headers=owner, json={"blocks": ["catalog", "appearance_draft"]}).status_code == 200
    initial = client.post(grants, headers=owner, json={"blocks": ["catalog"]}).json()
    set_store_decisions(monkeypatch, {other: store_policy()})
    assert_error(client.post(grants, headers=owner, json={"blocks": ["catalog"]}), 403, "store_legal_unavailable")
    assert_error(client.post(base + "/invitations", headers=owner, json={"email": email}), 403, "store_legal_unavailable")
    accept_url = base + "/invitations/accept"
    entry = {"token": invitation["token"]}
    assert_error(client.post(accept_url, headers=invitee, json=entry), 403, "store_legal_unavailable")
    mcp(client, initial["token"], "tools/list", status=403)
    assert client.post(assistant + "/report/catalog", headers=owner, json={}).status_code == 200
    assert client.get(base + "/orders/export", headers=owner).status_code == 200
    set_store_decisions(monkeypatch, {tenant: store_policy()})
    assert client.post(accept_url, headers=invitee, json=entry).status_code == 200
    assert mcp(client, initial["token"], "tools/call", {"name": "list_catalog"})["structuredContent"]["records"]
    blocked = store_policy()
    blocked["restriction"] = {"reason": "policy_review", "decision_ref": "TEST-REVIEW",
                              "decided_at": "2026-01-01T10:00:00Z", "review_at": "2026-01-08T10:00:00Z"}
    set_store_decisions(monkeypatch, {tenant: blocked})
    assert_error(client.post(grants, headers=owner, json={"blocks": ["catalog"]}), 403, "seller_store_restricted")
    mcp(client, initial["token"], "tools/list", status=403)
    assert client.delete(grants + "/" + initial["id"], headers=owner).status_code == 204
    mcp(client, initial["token"], "tools/list", status=401)


def test_new_integration_ingestion_checks_the_bound_shop(storefront, monkeypatch):
    client, tenant, _, host, foreign, key, _ = storefront
    secret = "test-webhook-fixture"
    webhook = "/internal/webhooks/test-fixture"
    monkeypatch.setenv("INTERNAL_API_KEYS_TOKEN", "test-internal-key")
    monkeypatch.setenv("SAAS_WEBHOOK_SECRETS", json.dumps({tenant: {"test-fixture": secret}}))
    body = b'{"event":"test"}'
    signature = hmac.new(secret.encode(), body, "sha256").hexdigest()
    hook_headers = {**host, "X-Signature": signature, "Idempotency-Key": "last-event"}
    assert client.post(webhook, headers=hook_headers, content=body).status_code == 200
    set_store_decisions(monkeypatch, {})
    operator = {"X-Internal-Token": "test-internal-key"}
    params = {"role": "readwrite", "tenant_id": tenant}
    assert_error(client.post("/internal/api-keys", params=params, headers=operator), 403, "store_legal_unavailable")
    assert_error(client.post("/api/v1/products:batch", headers={**key, **foreign}, json=[]), 403, "store_legal_unavailable")
    assert client.post(webhook, headers=hook_headers, content=body).status_code == 200
    new_headers = {**hook_headers, "Idempotency-Key": "next-event"}
    assert_error(client.post(webhook, headers=new_headers, content=body), 403, "store_legal_unavailable")
    assert client.get("/api/v1/orders/export", headers=key).status_code == 200
    unapproved = client.get("/api/v1/catalog/products", headers=host)
    assert unapproved.status_code == 403 and "set-cookie" not in unapproved.headers
    set_store_decisions(monkeypatch, {tenant: store_policy()})
    assert client.post("/api/v1/products:batch", headers=key, json=[]).status_code == 200
    assert client.post(webhook, headers=new_headers, content=body).status_code == 200
    assert client.post("/internal/api-keys", params=params, headers=operator).status_code == 200
    assert "guest_token=" in client.get("/api/v1/cart", headers=host).headers.get("set-cookie", "")
    with session_scope(tenant_id=tenant) as session:
        session.execute(text("DELETE FROM incoming_events WHERE tenant_id=:tenant"), {"tenant": tenant})


def test_address_archive_keeps_store_scope_during_restriction(seller_stores, saas, runtime_role, monkeypatch):
    client, tenant, other, owner, _, _, _ = seller_stores
    store = {"Host": f"shop-a-{saas[1]}.{saas[2]}"}
    foreign = {"Host": f"shop-b-{saas[1]}.{saas[2]}", "X-Tenant-Id": tenant}
    payload = {"display": "Test address", "country": "RU"}
    url = ADDRESSES
    own = {**owner, **store}
    created = client.post(url, headers=own, json=payload)
    assert created.status_code == 201
    item = f"{url}/{created.json()['id']}"
    set_store_decisions(monkeypatch, {other: store_policy()})
    assert client.get(url, headers=own).json() == [created.json()]
    assert client.get(url, headers={**owner, **foreign}).json() == []
    assert client.patch(item, headers={**owner, **foreign}, json=payload).status_code == 404
    assert_error(client.patch(item, headers=own, json=payload), 403, "store_legal_unavailable")
    assert client.delete(item, headers={**owner, **foreign}).status_code == 404
    assert client.delete(item, headers=own).status_code == 204
