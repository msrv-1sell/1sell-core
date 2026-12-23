from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.api import seller_onboarding
from src.core.api.ai_budget import settle_model_usage
from src.core.app import create_app
from src.core.db import session_scope
from src.core.repositories.access_tokens import AccessTokensRepository
from src.core.repositories.email_outbox import EmailOutboxRepository
from src.core.services import assistant_model


@pytest.fixture
def saas(monkeypatch):
    identifier = uuid4().hex[:12]
    zone = "example.test"
    mail_shop = f"mail-{identifier}"
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "saas")
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", f'{{"static-{identifier}.{zone}":"{mail_shop}"}}')
    monkeypatch.setenv("SAAS_SELF_SERVICE_DOMAIN", zone)
    monkeypatch.setenv("SAAS_SELF_SERVICE_MAIL_TENANT", mail_shop)
    monkeypatch.setenv("AUTH_MODE", "password")
    monkeypatch.setenv("BILLING_ADMIN_TOKEN", "test-operator-billing-token")
    monkeypatch.setattr(seller_onboarding, "_send_otp_email_sync", lambda *_: None)
    monkeypatch.setattr(seller_onboarding.secrets, "randbelow", lambda _: 1234)
    with session_scope(tenant_id="") as session:
        session.execute(text("INSERT INTO tenants (id, name) VALUES (:id, :id)"), {"id": mail_shop})
    yield TestClient(create_app()), identifier, zone, mail_shop
    pattern = f"%-{identifier}.{zone}"
    with session_scope(tenant_id="") as session:
        shops = session.scalars(text("SELECT id FROM tenants WHERE storefront_hostname LIKE :pattern"),
                                {"pattern": pattern}).all()
    for shop_id in shops:
        with session_scope(tenant_id=shop_id) as session:
            session.execute(text("DELETE FROM hosting_invoices WHERE tenant_id = :id"), {"id": shop_id})
    with session_scope(tenant_id="") as session:
        session.execute(text("DELETE FROM tenants WHERE id = :mail OR storefront_hostname LIKE :pattern"),
                        {"mail": mail_shop, "pattern": pattern})
        session.execute(text("DELETE FROM users WHERE email LIKE :pattern"), {"pattern": f"%-{identifier}@example.com"})


def account(saas, label):
    _, identifier, _, _ = saas
    email = f"{label}-{identifier}@example.com"
    token = uuid4().hex
    with session_scope(tenant_id="") as session:
        user_id = session.scalar(text("INSERT INTO users (email, is_confirmed) VALUES (:email, true) RETURNING id"),
                                 {"email": email})
        AccessTokensRepository(session).create(user_id, token, datetime(2030, 1, 1, tzinfo=timezone.utc))
    return {"Authorization": f"Bearer {token}"}


def shop(saas, label, headers):
    client, identifier, _, _ = saas
    assert client.post("/api/v1/seller/onboarding/code", headers=headers).status_code == 202
    response = client.post("/api/v1/seller/onboarding/shop", headers=headers,
                           json={"name": label, "slug": f"{label}-{identifier}", "code": "1234"})
    assert response.status_code == 201, response.text
    return response.json()


def usage_totals(tokens=0, cost=0, credits=0, unpriced=0):
    return {
        "tokens": str(tokens), "cost_microrubles": str(cost),
        "gitsell_credits": str(credits), "unpriced_events": str(unpriced),
    }


def test_self_service_verifies_mail_and_activates_only_claimed_address(saas):
    client, identifier, zone, mail_shop = saas
    owner, foreign = account(saas, "owner"), account(saas, "foreign")
    base = "/api/v1/seller/onboarding"
    slug = f"shop-{identifier}"
    hostname = f"{slug}.{zone}"
    data = {"name": "Тестовый магазин", "slug": slug, "code": "1234"}
    assert client.get(base).json() == {"domain": zone}
    assert client.post(base + "/shop", json=data).status_code == 401
    assert client.post(base + "/shop", headers=owner, json=data).status_code == 422
    assert client.get("/internal/v1/storefront", headers={"Host": hostname}).status_code == 403
    assert client.post(base + "/code", headers=owner).status_code == 202
    assert client.post(base + "/code", headers=owner).status_code == 429
    with session_scope(tenant_id=mail_shop) as session:
        message, = EmailOutboxRepository(session).get_pending(priority=1)
        assert message["to_email"] == f"owner-{identifier}@example.com"
        assert "1234" in message["body"]
    assert client.post(base + "/shop", headers=owner, json={**data, "code": "1111"}).status_code == 422
    response = client.post(base + "/shop", headers=owner, json=data)
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["hostname"] == hostname
    assert client.post(base + "/shop", headers=owner, json=data).json() == created
    assert client.post(base + "/code", headers=foreign).status_code == 202
    assert client.post(base + "/shop", headers=foreign, json=data).status_code == 409
    for reserved in ("seller", "demo", f"static-{identifier}"):
        assert client.post(base + "/shop", headers=foreign, json={**data, "slug": reserved}).status_code == 409
    assert client.get("/internal/v1/storefront", headers={"Host": hostname}).status_code == 204
    assert client.get("/api/v1/catalog/products", headers={"Host": hostname}).status_code == 200
    scope = f"/api/v1/seller/shops/{created['tenant_id']}"
    assert client.get(scope + "/domains", headers=owner).json() == [hostname]
    assert client.get(scope + "/domains", headers=foreign).status_code == 403
    with session_scope(tenant_id="") as session:
        session.execute(text("UPDATE tenants SET enabled = false WHERE id = :id"), {"id": created["tenant_id"]})
    assert client.get("/internal/v1/storefront", headers={"Host": hostname}).status_code == 403
    assert client.get("/api/v1/catalog/products", headers={"Host": hostname}).status_code == 404


def test_studio_license_names_are_reserved_across_storefront_bindings(saas, monkeypatch):
    client, _, _, mail_shop = saas
    owner, applicant = account(saas, "owner"), account(saas, "applicant")
    tenant = shop(saas, "ordinary", owner)["tenant_id"]
    label = "studio-lic-" + uuid4().hex
    reserved = label + ".1sell.ru"
    custom = label + ".example.test"
    neighboring = (label + "a.1sell.ru", label[:-1] + ".1sell.ru", label[:-1] + "z.1sell.ru")
    canonical = {custom: tenant, **dict.fromkeys(neighboring, tenant)}
    legacy_map = {**canonical, reserved: tenant, reserved.upper() + ".:443": tenant}
    monkeypatch.setenv("SAAS_SELF_SERVICE_DOMAIN", "1sell.ru")
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps(legacy_map))
    with session_scope(tenant_id="") as session:
        # A conflicting historical binding must not shadow the service hostname.
        session.execute(text("UPDATE tenants SET storefront_hostname=:host WHERE id=:tenant"),
                        {"host": reserved, "tenant": mail_shop})

    def assert_reserved_routes_closed():
        for value in (reserved, reserved.upper(), reserved + ".", reserved + ":443", reserved.upper() + ".:65535"):
            headers = {"Host": value, "X-Tenant-Id": tenant}
            response = client.get("/api/v1/catalog/products", headers=headers)
            assert response.status_code == 404 and response.json()["error"]["code"] == "storefront_not_found"
            assert "X-Tenant-Id" not in response.headers
            assert client.get("/internal/v1/storefront", headers=headers).status_code == 403
            assert client.get("/internal/v1/storefront/lookup", params={"hostname": value}).status_code == 403

    assert_reserved_routes_closed()
    scope = f"/api/v1/seller/shops/{tenant}/domains"
    assert client.get(scope, headers=owner).json() == sorted(canonical)
    assert client.get(scope, headers=applicant).status_code == 403
    for host in canonical:
        response = client.get("/api/v1/catalog/products", headers={"Host": host.upper() + ".:443"})
        assert response.status_code == 200 and response.headers["X-Tenant-Id"] == tenant
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps(canonical))
    assert_reserved_routes_closed()

    base = "/api/v1/seller/onboarding"
    assert client.post(base + "/code", headers=applicant).status_code == 202
    data = {"name": "Fixture shop", "slug": label, "code": "1234"}
    rejected = client.post(base + "/shop", headers=applicant, json=data)
    assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "seller_shop_address_unavailable"
    # The rejected request leaves the valid code available for a nearby, ordinary address.
    accepted = client.post(base + "/shop", headers=applicant, json={**data, "slug": label + "b"})
    assert accepted.status_code == 201
    claimed = accepted.json()
    try:
        assert client.get("/internal/v1/storefront", headers={"Host": claimed["hostname"]}).status_code == 204
        assert client.get("/api/v1/catalog/products", headers={"Host": claimed["hostname"]}).status_code == 200
    finally:
        with session_scope(tenant_id="") as session:
            session.execute(text("DELETE FROM tenants WHERE id=:id"), {"id": claimed["tenant_id"]})


def test_seller_requests_one_pro_invoice_and_reads_own_actual_ai_usage(saas, monkeypatch):
    client, _, _, _ = saas
    owner, foreign = account(saas, "owner"), account(saas, "foreign")
    shop_a, shop_b = shop(saas, "shop-a", owner), shop(saas, "shop-b", foreign)
    scope_a = f"/api/v1/seller/shops/{shop_a['tenant_id']}/hosting"
    scope_b = f"/api/v1/seller/shops/{shop_b['tenant_id']}/hosting"
    monkeypatch.delenv("SAAS_PRO_MONTHLY_KOPECKS", raising=False)
    assert client.get(scope_a, headers=owner).json()["pro_quote"] is None
    monkeypatch.setenv("SAAS_PRO_MONTHLY_KOPECKS", "99000")
    quote = client.get(scope_a, headers=owner).json()["pro_quote"]
    assert client.post(scope_a + "/invoices", json=quote, headers=foreign).status_code == 403
    assert client.post(scope_a + "/invoices", json={**quote, "amount_kopecks": "1"}, headers=owner).status_code == 409
    issued = client.post(scope_a + "/invoices", json=quote, headers=owner)
    assert issued.status_code == 201, issued.text
    assert issued.json()["period_status"] == "unpaid"
    assert client.post(scope_a + "/invoices", json=quote, headers=owner).json() == issued.json()
    report = client.get(scope_a, headers=owner).json()
    assert report["pro_quote"] is None and report["plan"] == "free"
    assert report["invoices"] == [issued.json()]

    meter = f"/internal/v1/billing/tenants/{shop_a['tenant_id']}/ai-usage"
    reporter = {"Authorization": "Bearer test-operator-billing-token"}
    event = {"event_id": str(uuid4()), "occurred_at": datetime.now(timezone.utc).isoformat(),
             "tokens": 4321, "cost_microrubles": 1234567}
    assert client.post(meter, json=event, headers=owner).status_code == 401
    assert client.post(meter, json=event, headers=reporter).status_code == 202
    assert client.post(meter, json=event, headers=reporter).status_code == 202
    assert client.post(meter, json={**event, "tokens": 4322}, headers=reporter).status_code == 409
    assert client.get(scope_a, headers=owner).json()["ai_usage"] == usage_totals(4321, 1234567)
    assert client.get(scope_b, headers=foreign).json()["ai_usage"] == usage_totals()


def test_assistant_reserves_budget_before_model_calls_and_settles_once(saas, monkeypatch):
    client, _, _, _ = saas
    owner, foreign = account(saas, "owner"), account(saas, "foreign")
    own = shop(saas, "shop-a", owner)["tenant_id"]
    other = shop(saas, "shop-b", foreign)["tenant_id"]
    internal = f"/internal/v1/billing/tenants/{own}/ai-usage"
    reservations = internal + "/reservations"
    operator = {"Authorization": "Bearer test-operator-billing-token"}
    runtime = {"Authorization": "Bearer test-assistant-runtime-token"}
    scope = f"/api/v1/seller/shops/{own}/hosting"
    monkeypatch.setenv("AI_ASSISTANT_RUNTIME_TOKEN", "test-assistant-runtime-token")
    monkeypatch.delenv("SAAS_AI_FREE_TOKENS_PER_MONTH", raising=False)
    data = {"event_id": str(uuid4()), "max_tokens": 60}
    assert client.post(reservations, headers=owner, json=data).status_code == 401
    assert client.post(reservations, headers=operator, json=data).status_code == 401
    assert client.post(reservations, headers=runtime, json=data).status_code == 403
    assert client.post(internal, headers=runtime, json={
        "event_id": data["event_id"], "occurred_at": datetime.now(timezone.utc).isoformat(),
        "tokens": 0, "cost_microrubles": 0,
    }).status_code == 401
    monkeypatch.setenv("SAAS_AI_FREE_TOKENS_PER_MONTH", "100")

    # Two independent calls share one shop budget and must serialize.
    second = {**data, "event_id": str(uuid4())}
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = list(pool.map(lambda value: client.post(reservations, headers=runtime, json=value), (data, second)))
    assert sorted(result.status_code for result in attempts) == [201, 429]
    accepted = next(result.json() for result in attempts if result.status_code == 201)
    assert accepted["may_call_model"] is True
    event_id = accepted["event_id"]
    payload = {"event_id": event_id, "max_tokens": 60}
    retry = client.post(reservations, headers=runtime, json=payload)
    assert retry.status_code == 200 and retry.json()["may_call_model"] is False
    assert client.post(reservations, headers=runtime, json={**payload, "max_tokens": 59}).status_code == 409
    assert client.get(scope, headers=owner).json()["assistant_budget"] == {
        "limit": "100", "used": "0", "reserved": "60", "remaining": "40",
    }
    assert client.get(scope, headers=foreign).status_code == 403
    assert client.get(f"/api/v1/seller/shops/{other}/hosting", headers=foreign).json()["assistant_budget"]["remaining"] == "100"
    assert client.post(internal, headers=operator, json={
        "event_id": event_id, "occurred_at": accepted["reserved_at"], "tokens": 0, "cost_microrubles": 0,
    }).status_code == 409

    settle = f"{reservations}/{event_id}"
    usage = {"tokens": 25, "cost_microrubles": 1250000}
    assert client.put(settle, headers=runtime, json=usage).json()["status"] == "settled"
    assert client.put(settle, headers=runtime, json=usage).status_code == 200
    assert client.put(settle.replace(own, other), headers=runtime, json=usage).status_code == 404
    assert client.put(settle, headers=runtime, json={**usage, "tokens": 26}).status_code == 409
    replay = client.post(reservations, headers=runtime, json=payload)
    assert replay.status_code == 200 and replay.json()["status"] == "settled"
    report = client.get(scope, headers=owner).json()
    assert report["ai_usage"] == usage_totals(25, 1250000)
    assert report["assistant_budget"] == {"limit": "100", "used": "25", "reserved": "0", "remaining": "75"}


def test_assistant_uses_current_plan_and_charges_the_month_of_reservation(saas, monkeypatch):
    class Clock(datetime):
        instant = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr("src.core.api.ai_budget.datetime", Clock)
    monkeypatch.setattr("src.core.api.billing.datetime", Clock)
    monkeypatch.setattr("src.core.api.seller_operations.datetime", Clock)
    monkeypatch.setenv("AI_ASSISTANT_RUNTIME_TOKEN", "test-assistant-runtime-token")
    monkeypatch.setenv("SAAS_AI_FREE_TOKENS_PER_MONTH", "10")
    monkeypatch.setenv("SAAS_AI_PRO_TOKENS_PER_MONTH", "100")
    client, _, _, _ = saas
    owner = account(saas, "owner")
    own = shop(saas, "shop", owner)["tenant_id"]
    operator = {"Authorization": "Bearer test-operator-billing-token"}
    runtime = {"Authorization": "Bearer test-assistant-runtime-token"}
    internal = f"/internal/v1/billing/tenants/{own}"
    reservations = internal + "/ai-usage/reservations"
    report = f"/api/v1/seller/shops/{own}/hosting"
    data = {"event_id": str(uuid4()), "max_tokens": 60}
    assert client.post(reservations, headers=runtime, json=data).status_code == 429
    assert client.put(internal + "/plan", headers=operator, json={"plan": "pro"}).status_code == 200
    assert client.post(reservations, headers=runtime, json=data).status_code == 201
    assert client.put(internal + "/plan", headers=operator, json={"plan": "free"}).status_code == 200
    assert client.get(report, headers=owner).json()["assistant_budget"]["remaining"] == "0"

    Clock.instant = datetime(2027, 1, 1, tzinfo=timezone.utc)
    prior = f"{reservations}/{data['event_id']}"
    assert client.put(prior, headers=runtime, json={"tokens": 70, "cost_microrubles": 42}).status_code == 200
    assert client.get(report, headers=owner).json()["assistant_budget"] == {
        "limit": "10", "used": "0", "reserved": "0", "remaining": "10",
    }
    next_call = {"event_id": str(uuid4()), "max_tokens": 10}
    assert client.post(reservations, headers=runtime, json=next_call).status_code == 201
    assert client.put(f"{reservations}/{next_call['event_id']}", headers=runtime,
                      json={"tokens": 0, "cost_microrubles": 0}).status_code == 200
    assert client.get(report, headers=owner).json()["assistant_budget"]["remaining"] == "10"
    assert client.get(report, headers=owner).json()["ai_usage"] == usage_totals()
    jan_call = {"event_id": str(uuid4()), "max_tokens": 10}
    assert client.post(reservations, headers=runtime, json=jan_call).status_code == 201
    settle_model_usage(own, UUID(jan_call["event_id"]), tokens=1, gitsell_credits=5)
    assert client.get(report, headers=owner).json()["ai_usage"] == usage_totals(1, credits=5, unpriced=1)
    Clock.instant = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
    assert client.get(report, headers=owner).json()["ai_usage"] == usage_totals(70, 42)
    assert client.get(internal + "/ai-usage", headers=operator).json() == {
        "period": {"start": "2026-12-01T00:00:00+00:00", "end": "2027-01-01T00:00:00+00:00"},
        **usage_totals(70, 42),
    }


def test_legacy_zero_settlement_can_be_replayed_without_claiming_known_cost(saas, monkeypatch):
    client, _, _, _ = saas
    owner = account(saas, "owner")
    tenant = shop(saas, "shop", owner)["tenant_id"]
    event_id = str(uuid4())
    occurred_at = datetime.now(timezone.utc)
    with session_scope(tenant_id=tenant) as session:
        # A previous image writes no GitSell columns, including during image rollback.
        session.execute(text("""
            INSERT INTO ai_usage_events (tenant_id, event_id, occurred_at, reserved_tokens, tokens, cost_microrubles)
            VALUES (:tenant, :event, :at, 60, 0, 0)
        """), {"tenant": tenant, "event": event_id, "at": occurred_at})
        session.execute(text("""
            UPDATE ai_usage_events SET tokens = 25, cost_microrubles = 0, settled_at = now()
            WHERE tenant_id = :tenant AND event_id = :event
        """), {"tenant": tenant, "event": event_id})

    meter = f"/internal/v1/billing/tenants/{tenant}/ai-usage"
    reporter = {"Authorization": "Bearer test-operator-billing-token"}
    operator_event = {"event_id": str(uuid4()), "occurred_at": occurred_at.isoformat(),
                      "tokens": 1, "cost_microrubles": 0}
    assert client.post(meter, json=operator_event, headers=reporter).status_code == 202
    monkeypatch.setenv("AI_ASSISTANT_RUNTIME_TOKEN", "test-assistant-runtime-token")
    runtime = {"Authorization": "Bearer test-assistant-runtime-token"}
    assert client.put(f"{meter}/reservations/{event_id}", headers=runtime, json={
        "tokens": 25, "cost_microrubles": 0,
    }).status_code == 200
    assert client.put(f"{meter}/reservations/{event_id}", headers=runtime, json={
        "tokens": 25, "cost_microrubles": 1,
    }).status_code == 409
    report = client.get(f"/api/v1/seller/shops/{tenant}/hosting", headers=owner)
    assert report.json()["ai_usage"] == usage_totals(26, unpriced=1)


def test_gitsell_response_metering_uses_its_own_headers_and_frozen_price(saas, monkeypatch):
    client, identifier, _, _ = saas
    owner, foreign, staff = [account(saas, role) for role in ("owner", "foreign", "staff")]
    a = shop(saas, "shop-a", owner)["tenant_id"]
    b = shop(saas, "shop-b", foreign)["tenant_id"]
    with session_scope(tenant_id=a) as session:
        session.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role)
            SELECT :tenant, id, 'staff' FROM users WHERE email = :email
        """), {"tenant": a, "email": f"staff-{identifier}@example.com"})
    settings = "AI_ASSISTANT_GITSELL_MICRORUBLES_PER_CREDIT"
    monkeypatch.setenv("AI_ASSISTANT_PROVIDER_KEY", "synthetic-transport-key")
    monkeypatch.setenv("AI_ASSISTANT_PROVIDER_URL", "https://synthetic.invalid/api/v1")
    monkeypatch.setenv("AI_ASSISTANT_MODEL", "synthetic-model")
    monkeypatch.setenv("SAAS_AI_FREE_TOKENS_PER_MONTH", "20000")
    monkeypatch.setenv(settings, "2500")
    roots = {tenant: f"/api/v1/seller/shops/{tenant}" for tenant in (a, b)}
    for tenant, headers in ((a, owner), (b, foreign)):
        assert client.put(roots[tenant] + "/assistant", headers=headers, json={"blocks": ["catalog"]}).status_code == 200

    controls = {"headers": [("X-Gitsell-Tokens-Spent", "7")], "transport_error": False,
                "change_price": True, "screening_refused": False, "missing_usage": False}
    event_ids = []

    def handle(request):
        assert request.url.host == "synthetic.invalid"
        if request.url.path == "/api/ai-proxy/privacy/check-text":
            return httpx.Response(200, headers={"X-Gitsell-Tokens-Spent": "999"}, json={
                "masked_text": "redacted-question", "foreign_transfer": controls["screening_refused"],
                "usage": {"total_tokens": 987},
            })
        assert request.method == "POST" and request.url.path == "/api/v1/responses"
        assert "redacted-question" in request.content.decode() and "sensitive-question-fixture" not in request.content.decode()
        event_ids.append(UUID(request.headers["X-Request-ID"]))
        if controls["change_price"]:
            monkeypatch.setenv(settings, "5000")
            controls["change_price"] = False
        if controls["transport_error"]:
            raise httpx.ReadTimeout("synthetic response not received", request=request)
        return httpx.Response(200, headers=controls["headers"], json={
            "id": "resp_synthetic", "object": "response", "created_at": 1760000000,
            "model": "synthetic-model", "status": "completed", "parallel_tool_calls": False,
            "tools": [], "tool_choice": "auto",
            "output": [{
                "id": "msg_synthetic", "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "annotations": [],
                             "text": json.dumps({"block": "catalog", "query": None, "channel": None})}],
            }],
            "usage": None if controls["missing_usage"] else {
                "input_tokens": 100, "input_tokens_details": {"cached_tokens": 0},
                "output_tokens": 23, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 123,
            },
        })

    class MockClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(assistant_model.httpx, "AsyncClient", MockClient)

    def ask(tenant=a, headers=owner, expected=200):
        response = client.post(roots[tenant] + "/assistant/ask", headers=headers,
                               json={"text": "sensitive-question-fixture"})
        assert response.status_code == expected, response.text
        return response.json()

    def report(tenant=a, headers=owner):
        response = client.get(roots[tenant] + "/hosting", headers=headers)
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
        return response.json()

    def event(tenant, event_id):
        with session_scope(tenant_id=tenant) as session:
            return session.execute(text("""
                SELECT tokens, gitsell_credits, gitsell_microrubles_per_credit, cost_microrubles, cost_known, settled_at
                FROM ai_usage_events WHERE tenant_id = :tenant AND event_id = :id
            """), {"tenant": tenant, "id": event_id}).mappings().one()

    assert ask()["block"] == "catalog"
    first = event(a, event_ids[-1])
    assert (first["tokens"], first["gitsell_credits"], first["gitsell_microrubles_per_credit"],
            first["cost_microrubles"], first["cost_known"]) == (123, 7, 2500, 17500, True)
    assert report()["ai_usage"] == usage_totals(123, 17500, 7)
    assert settle_model_usage(a, event_ids[-1], tokens=123, gitsell_credits=7).status == "settled"
    with pytest.raises(HTTPException) as conflict:
        settle_model_usage(a, event_ids[-1], tokens=123, gitsell_credits=8)
    assert conflict.value.status_code == 409
    assert report()["ai_usage"] == usage_totals(123, 17500, 7)

    controls["headers"] = []
    ask()
    missing = event(a, event_ids[-1])
    assert missing["gitsell_credits"] is None and missing["cost_known"] is False
    assert missing["gitsell_microrubles_per_credit"] == 5000
    assert report()["ai_usage"] == usage_totals(246, 17500, 7, 1)

    monkeypatch.delenv(settings)
    controls["headers"] = [("X-Gitsell-Tokens-Spent", "0")]
    ask()
    zero = event(a, event_ids[-1])
    assert (zero["gitsell_credits"], zero["gitsell_microrubles_per_credit"],
            zero["cost_microrubles"], zero["cost_known"]) == (0, None, 0, True)
    assert report()["ai_usage"] == usage_totals(369, 17500, 7, 1)

    controls["headers"] = [("X-Gitsell-Tokens-Spent", "9")]
    ask(b, foreign)
    unpriced = event(b, event_ids[-1])
    assert (unpriced["gitsell_credits"], unpriced["gitsell_microrubles_per_credit"], unpriced["cost_known"]) == (9, None, False)
    assert report(b, foreign)["ai_usage"] == usage_totals(123, 0, 9, 1)
    assert settle_model_usage(b, event_ids[-1], tokens=123, gitsell_credits=9).status == "settled"
    with pytest.raises(HTTPException) as conflict:
        settle_model_usage(b, event_ids[-1], tokens=123, gitsell_credits=10)
    assert conflict.value.status_code == 409
    assert report()["ai_usage"] == usage_totals(369, 17500, 7, 1)

    monkeypatch.setenv(settings, str(2**63 - 1))
    controls["headers"] = [("X-Gitsell-Tokens-Spent", "2")]
    ask()
    too_large = event(a, event_ids[-1])
    assert too_large["gitsell_credits"] == 2 and too_large["cost_known"] is False
    assert report()["ai_usage"] == usage_totals(492, 17500, 9, 2)

    monkeypatch.setenv(settings, "invalid-price")
    controls["headers"] = [("X-Gitsell-Tokens-Spent", "3")]
    ask()
    assert event(a, event_ids[-1])["gitsell_microrubles_per_credit"] is None
    monkeypatch.setenv(settings, "2500")
    controls["headers"] = [("X-Gitsell-Tokens-Spent", "3"), ("X-Gitsell-Tokens-Spent", "4")]
    ask()
    assert event(a, event_ids[-1])["gitsell_credits"] is None
    assert report()["ai_usage"] == usage_totals(738, 17500, 12, 4)

    controls["screening_refused"] = True
    calls = len(event_ids)
    assert ask(expected=502)["error"]["code"] == "assistant_screening_unavailable"
    assert len(event_ids) == calls
    assert report()["assistant_budget"]["reserved"] == "0"
    controls["screening_refused"] = False
    controls["transport_error"] = True
    assert ask(expected=502)["error"]["code"] == "assistant_model_unavailable"
    opened = event(a, event_ids[-1])
    assert opened["settled_at"] is None and opened["gitsell_microrubles_per_credit"] == 2500
    assert report()["assistant_budget"] == {"limit": "20000", "used": "738", "reserved": "3000", "remaining": "16262"}
    controls.update(transport_error=False, missing_usage=True, headers=[("X-Gitsell-Tokens-Spent", "7")])
    assert ask(expected=502)["error"]["code"] == "assistant_usage_unavailable"
    assert event(a, event_ids[-1])["settled_at"] is None
    assert report()["assistant_budget"]["reserved"] == "6000"
    assert report()["ai_usage"] == usage_totals(738, 17500, 12, 4)
    assert client.get(roots[a] + "/hosting", headers=staff).status_code == 403
    assert client.get(roots[a] + "/hosting", headers=foreign).status_code == 403
    for tenant, expected in ((a, usage_totals(738, 17500, 12, 4)), (b, usage_totals(123, 0, 9, 1))):
        operator = {"Authorization": "Bearer test-operator-billing-token"}
        metered = client.get(f"/internal/v1/billing/tenants/{tenant}/ai-usage", headers=operator)
        assert metered.status_code == 200
        assert {k: v for k, v in metered.json().items() if k != "period"} == expected


@pytest.mark.parametrize("mode", [None, "Provider", "provider"])
def test_assistant_text_screening_mode_for_buyer_and_seller(saas, monkeypatch, caplog, mode):
    client, _, _, _ = saas
    owner = account(saas, "owner")
    store = shop(saas, "shop", owner)
    tenant_id = store["tenant_id"]
    seller = f"/api/v1/seller/shops/{tenant_id}"
    monkeypatch.setenv("AI_ASSISTANT_PROVIDER_KEY", "synthetic-screening-key")
    monkeypatch.setenv("AI_ASSISTANT_PROVIDER_URL", "https://synthetic.invalid/api/v1")
    monkeypatch.setenv("AI_ASSISTANT_MODEL", "synthetic-model")
    monkeypatch.setenv("AI_ASSISTANT_DEMO_TENANT", tenant_id)
    monkeypatch.setenv("AI_ASSISTANT_DEMO_TOKENS_PER_MONTH", "20000")
    monkeypatch.setenv("AI_ASSISTANT_GITSELL_MICRORUBLES_PER_CREDIT", "2500")
    if mode is None:
        monkeypatch.delenv("AI_ASSISTANT_TEXT_SCREENING", raising=False)
    else:
        monkeypatch.setenv("AI_ASSISTANT_TEXT_SCREENING", mode)
    assert client.put(seller + "/assistant", headers=owner, json={"blocks": ["catalog"]}).status_code == 200

    calls = []
    controls = {"target": "seller", "refuse": False}
    privacy_path = "/api/ai-proxy/privacy/check-text"
    model_path = "/api/v1/responses"
    provider_mode = mode == "provider"

    def handle(request):
        calls.append(request.url.path)
        assert request.url.host == "synthetic.invalid" and request.method == "POST"
        target = controls["target"]
        raw = f"unmasked-fixture-{target}"
        masked = f"masked-by-check-{target}"
        if request.url.path == privacy_path:
            assert not provider_mode
            assert json.loads(request.content) == {"text": raw}
            assert "Authorization" not in request.headers
            return httpx.Response(200, json={"masked_text": masked, "foreign_transfer": controls["refuse"]})

        assert request.url.path == model_path
        assert request.headers["Authorization"] == "Bearer synthetic-screening-key"
        assert UUID(request.headers["X-Request-ID"])
        body = json.loads(request.content)
        assert body["store"] is False
        model_input = json.dumps(body["input"])
        assert (raw if provider_mode else masked) in model_input
        assert (masked if provider_mode else raw) not in model_input
        if controls["refuse"]:
            return httpx.Response(422, json={"error": {"code": "provider_privacy_blocked", "message": raw}})
        output = {"block": "catalog", "query": None, "channel": None} if target == "seller" else {
            "shopping": False, "query": None, "color": None, "size": None, "total_kopecks": None, "quantity": 1,
        }
        return httpx.Response(200, headers={"X-Gitsell-Tokens-Spent": "7"}, json={
            "id": "resp_synthetic", "object": "response", "created_at": 1760000000,
            "model": "synthetic-model", "status": "completed", "parallel_tool_calls": False,
            "tools": [], "tool_choice": "auto",
            "output": [{"id": "msg_synthetic", "type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "annotations": [], "text": json.dumps(output)}]}],
            "usage": {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 0},
                      "output_tokens": 23, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 123},
        })

    class MockClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(assistant_model.httpx, "AsyncClient", MockClient)

    def request(target):
        controls["target"] = target
        path, field, headers = (seller + "/assistant/ask", "text", owner) if target == "seller" else (
            "/api/v1/assistant/search", "query", {"Host": store["hostname"]},
        )
        spoofed_mode = "check-text" if provider_mode else "provider"
        return client.post(path, headers={**headers, "X-AI-Assistant-Text-Screening": spoofed_mode},
                           params={"screening": spoofed_mode}, json={field: f"unmasked-fixture-{target}"})

    assert request("seller").json()["block"] == "catalog"
    assert request("buyer").json() == {"shopping": False, "items": []}
    expected_paths = [model_path] if provider_mode else [privacy_path, model_path]
    assert calls == expected_paths * 2
    report = client.get(seller + "/hosting", headers=owner).json()
    assert report["ai_usage"] == usage_totals(246, 35000, 14)
    assert report["assistant_budget"]["reserved"] == "0"

    controls["refuse"] = True
    refused = request("seller")
    assert refused.status_code == 502 and "unmasked-fixture" not in refused.text
    assert refused.json()["error"]["code"] == (
        "assistant_model_unavailable" if provider_mode else "assistant_screening_unavailable"
    )
    assert calls == expected_paths * 2 + [model_path if provider_mode else privacy_path]
    report = client.get(seller + "/hosting", headers=owner).json()
    assert report["ai_usage"] == usage_totals(246, 35000, 14)
    assert report["assistant_budget"]["reserved"] == ("3000" if provider_mode else "0")
    assert "unmasked-fixture" not in caplog.text and "masked-by-check" not in caplog.text
    monkeypatch.setenv("AI_ASSISTANT_DEMO_TOKENS_PER_MONTH", "100")
    previous_calls = list(calls)
    assert request("buyer").status_code == 429
    assert calls == previous_calls
