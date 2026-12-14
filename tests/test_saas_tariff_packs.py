from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from threading import Barrier
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from src.core import db
from src.core.api import ai_budget, billing, seller_operations, storefront_assistant
from src.core.api.seller_agent import SelectedTool
from src.core.db import session_scope
from src.core.services import assistant_model, hosting
from test_saas_self_service import account, saas, shop

OPERATOR = {"Authorization": "Bearer test-operator-billing-token"}
RUNTIME = {"Authorization": "Bearer test-assistant-runtime-token"}
SEARCH = "/api/v1/assistant/search"


@pytest.fixture
def tariffs(saas, monkeypatch):
    class Clock(datetime):
        instant = datetime(2028, 2, 29, 23, 50, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    for module in (ai_budget, billing, seller_operations, storefront_assistant):
        monkeypatch.setattr(module, "datetime", Clock)
    for key, value in {
        "SAAS_PRO_MONTHLY_KOPECKS": "269000", "SAAS_PRO_ANNUAL_KOPECKS": "2690000",
        "SAAS_AI_FREE_TOKENS_PER_MONTH": "50000", "SAAS_AI_PRO_TOKENS_PER_MONTH": "1000000",
        "AI_ASSISTANT_RUNTIME_TOKEN": "test-assistant-runtime-token",
    }.items():
        monkeypatch.setenv(key, value)
    for key in ("SAAS_AI_PACKS_ENABLED", "SAAS_STOREFRONT_AI_ENABLED", "AI_ASSISTANT_DEMO_TENANT"):
        monkeypatch.delenv(key, raising=False)
    client = saas[0]
    owner_a, owner_b, staff = [account(saas, role) for role in ("owner-a", "owner-b", "staff")]
    a, b = [shop(saas, f"shop-{name}", headers)["tenant_id"] for name, headers in (("a", owner_a), ("b", owner_b))]
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({"a.example.test": a, "b.example.test": b}))
    with session_scope(tenant_id=a) as session:
        session.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role)
            SELECT :tenant, id, 'staff' FROM users WHERE email = :email
        """), {"tenant": a, "email": f"staff-{saas[1]}@example.com"})
    try:
        with client:
            yield client, Clock, a, b, owner_a, owner_b, staff
    finally:
        for tenant in (a, b):
            with session_scope(tenant_id=tenant) as session:
                for table in ("ai_pack_invoices", "order_items", "orders"):
                    session.execute(text(f"DELETE FROM {table} WHERE tenant_id = :tenant"), {"tenant": tenant})


def home(tenant):
    return f"/api/v1/seller/shops/{tenant}/hosting"


def internal(tenant):
    return f"/internal/v1/billing/tenants/{tenant}"


def summary(client, tenant, owner):
    response = client.get(home(tenant), headers=owner)
    assert response.status_code == 200, response.text
    return response.json()


def pack_request(code="ai-500k", tokens="500000", amount="29000"):
    return {"request_id": str(uuid4()), "code": code, "tokens": tokens, "amount_kopecks": amount}


def issue_pack(client, tenant, owner, body):
    response = client.post(home(tenant) + "/ai-pack-invoices", headers=owner, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def receipt_path(tenant, invoice):
    return internal(tenant) + f"/ai-pack-invoices/{invoice['id']}/receipt"


def confirm_pack(client, tenant, invoice):
    response = client.post(receipt_path(tenant, invoice), headers=OPERATOR, json={
        "bank_operation_id": uuid4().hex, "amount_kopecks": invoice["amount_kopecks"],
    })
    assert response.status_code == 200, response.text
    return response.json()


def reserve(client, tenant, tokens):
    path = internal(tenant) + "/ai-usage/reservations"
    event_id = str(uuid4())
    response = client.post(path, headers=RUNTIME, json={"event_id": event_id, "max_tokens": tokens})
    assert response.status_code == 201, response.text
    return path + "/" + event_id


def settle(client, path, tokens, status=200):
    response = client.put(path, headers=RUNTIME, json={"tokens": tokens, "cost_microrubles": 0})
    assert response.status_code == status, response.text
    return response.json()


def test_annual_and_monthly_quotes_hold_one_period_and_keep_utc_quotas(tariffs, monkeypatch):
    client, clock, a, b, owner_a, owner_b, staff = tariffs
    first = summary(client, a, owner_a)
    assert first["orders_limit"] == 100 and first["sku_limit"] == 1000
    assert first["assistant_details"] == {"included_limit": "50000", "included_remaining": "50000",
        "pack_remaining": "0", "reservation_tokens": "3000", "estimate_tokens": "1000", "estimated_requests": "48"}
    month, annual = first["pro_quote"], first["pro_annual_quote"]
    assert month == {"amount_kopecks": "269000", "period_start": "2028-02-29T00:00:00Z",
                     "period_end": "2028-03-29T00:00:00Z"}
    assert annual == {"amount_kopecks": "2690000", "period_start": "2028-02-29T00:00:00Z",
                      "period_end": "2029-02-28T00:00:00Z"}
    path = home(a) + "/invoices"
    assert client.post(path, headers=staff, json=annual).status_code == 403
    assert client.post(path, headers=owner_b, json=annual).status_code == 403
    assert client.post(path, headers=owner_a, json={**annual, "amount_kopecks": "1"}).status_code == 409
    created = client.post(path, headers=owner_a, json=annual)
    assert created.status_code == 201 and created.json()["period_status"] == "unpaid"
    assert client.post(path, headers=owner_a, json=month).status_code == 409
    assert client.post(path, headers=owner_a, json=annual).json() == created.json()
    unpaid = summary(client, a, owner_a)
    assert (unpaid["plan"], unpaid["pro_quote"], unpaid["pro_annual_quote"]) == ("free", None, None)
    with session_scope(tenant_id=a) as session:
        invoice_id = session.scalar(text("SELECT id FROM hosting_invoices WHERE tenant_id = :tenant"), {"tenant": a})
    paid = client.post(internal(a) + f"/invoices/{invoice_id}/receipt", headers=OPERATOR,
                       json={"bank_operation_id": uuid4().hex, "amount_kopecks": 2690000})
    assert paid.status_code == 200
    active = summary(client, a, owner_a)
    assert (active["plan"], active["orders_limit"], active["sku_limit"]) == ("pro", 5000, 100000)
    assert active["assistant_budget"]["limit"] == "1000000"
    assert active["pro_annual_quote"]["period_start"] == annual["period_end"]
    with session_scope(tenant_id=a) as session:
        session.execute(text("INSERT INTO orders (tenant_id, id, status, channel, created_at) "
                             "VALUES (:tenant, :id, 'new', 'web', :at)"),
                        {"tenant": a, "id": uuid4().hex, "at": clock.instant})
    settle(client, reserve(client, a, 3000), 1200)
    assert summary(client, a, owner_a)["orders_count"] == 1
    clock.instant = datetime(2028, 3, 1, tzinfo=timezone.utc)
    rollover = summary(client, a, owner_a)
    assert rollover["orders_count"] == 0 and rollover["assistant_budget"]["remaining"] == "1000000"
    assert rollover["period_end"] == annual["period_end"]
    clock.instant = datetime(2029, 2, 28, tzinfo=timezone.utc)
    assert summary(client, a, owner_a)["plan"] == "free"
    assert summary(client, b, owner_b)["plan"] == "free"
    monkeypatch.delenv("SAAS_PRO_ANNUAL_KOPECKS")
    assert summary(client, b, owner_b)["pro_annual_quote"] is None
    assert summary(client, b, owner_b)["pro_quote"] is not None


def test_pack_receipts_are_idempotent_cross_kind_and_private(tariffs, monkeypatch):
    client, _, a, b, owner_a, owner_b, staff = tariffs
    route = home(a) + "/ai-pack-invoices"
    body = pack_request()
    assert summary(client, a, owner_a)["ai_pack_offers"] == []
    assert client.post(route, headers=owner_a, json=body).status_code == 409
    monkeypatch.setenv("SAAS_AI_PACKS_ENABLED", "1")
    assert summary(client, a, owner_a)["ai_pack_offers"] == [
        {"code": "ai-500k", "tokens": "500000", "amount_kopecks": "29000"},
        {"code": "ai-2m", "tokens": "2000000", "amount_kopecks": "99000"},
        {"code": "ai-10m", "tokens": "10000000", "amount_kopecks": "399000"},
    ]
    assert client.post(route, json=body).status_code == 401
    for headers in (staff, owner_b, OPERATOR):
        assert client.post(route, headers=headers, json=body).status_code in (401, 403)
    assert client.post(route, headers=owner_a, json={**body, "amount_kopecks": "28999"}).status_code == 409
    invoice_a = issue_pack(client, a, owner_a, body)
    invoice_b = issue_pack(client, b, owner_b, body)
    assert invoice_a["id"] != invoice_b["id"]
    assert issue_pack(client, a, owner_a, body) == invoice_a
    assert client.post(route, headers=owner_a, json={**body, "tokens": "42"}).status_code == 409
    assert summary(client, a, owner_a)["assistant_details"]["pack_remaining"] == "0"

    bank = {"bank_operation_id": uuid4().hex, "amount_kopecks": "29000"}
    path_a, path_b = receipt_path(a, invoice_a), receipt_path(b, invoice_b)
    assert client.post(path_a, headers=owner_a, json=bank).status_code == 401
    assert client.post(path_a, headers=RUNTIME, json=bank).status_code == 401
    assert client.post(receipt_path(b, invoice_a), headers=OPERATOR, json=bank).status_code == 404
    assert client.post(path_a, headers=OPERATOR, json={**bank, "amount_kopecks": "100"}).status_code == 409
    # Simultaneous confirmation of the same invoice and use of the same operation in another shop.
    barrier = Barrier(3)

    def confirm(path):
        barrier.wait(timeout=10)
        return client.post(path, headers=OPERATOR, json=bank)

    with ThreadPoolExecutor(max_workers=3) as executor:
        result_a, replay_a, result_b = executor.map(confirm, (path_a, path_a, path_b))
    if result_a.status_code == 200:
        assert result_a.json() == replay_a.json() and result_b.status_code == 409
        primary, receiver, headers = result_a, a, owner_a
    else:
        assert result_a.status_code == replay_a.status_code == 409 and result_b.status_code == 200
        primary, receiver, headers = result_b, b, owner_b
    assert primary.json()["status"] == "paid"
    assert set(primary.json()) == {"id", "external_number", "code", "tokens", "amount_kopecks", "status", "paid_at"}
    assert summary(client, receiver, headers)["assistant_details"]["pack_remaining"] == "500000"
    assert summary(client, receiver, headers)["plan"] == "free"

    pro = client.post(internal(a) + "/invoices", headers=OPERATOR, json={
        "external_number": f"SYNTH-{uuid4().hex}", "plan": "pro", "amount_kopecks": 29000,
        "period_start": "2028-02-01T00:00:00Z", "period_end": "2028-02-02T00:00:00Z",
    })
    assert pro.status_code == 200, pro.text
    pro_receipt = internal(a) + f"/invoices/{pro.json()['id']}/receipt"
    repeated = client.post(pro_receipt, headers=OPERATOR, json={**bank, "amount_kopecks": 29000})
    assert repeated.status_code == 409 and repeated.json()["error"]["code"] == "bank_operation_already_recorded"
    pro_bank = uuid4().hex
    assert client.post(pro_receipt, headers=OPERATOR,
                       json={"bank_operation_id": pro_bank, "amount_kopecks": 29000}).status_code == 200
    still_unpaid = path_b if receiver == a else path_a
    assert client.post(still_unpaid, headers=OPERATOR, json={**bank, "bank_operation_id": pro_bank}).status_code == 409
    with session_scope(tenant_id=b) as session:
        assert session.scalar(text("SELECT count(*) FROM ai_pack_invoices WHERE tenant_id = :tenant"), {"tenant": a}) == 0
        assert session.scalar(text("SELECT count(*) FROM hosting_bank_receipts WHERE tenant_id = :tenant"), {"tenant": a}) == 0
    with session_scope(tenant_id=receiver) as session:
        removed = session.execute(text("DELETE FROM hosting_bank_receipts WHERE bank_operation_id = :key"),
                                  {"key": bank["bank_operation_id"]})
        assert removed.rowcount == 0
    with pytest.raises(DBAPIError) as denied:
        with session_scope(tenant_id=b) as session:
            session.execute(text("""
                INSERT INTO hosting_bank_receipts VALUES (:operation, :tenant, :id, 'ai_pack')
            """), {"operation": uuid4().hex, "tenant": a, "id": uuid4()})
    assert denied.value.orig.pgcode == "42501"
    monkeypatch.setenv("SAAS_AI_PACKS_ENABLED", "0")
    assert summary(client, receiver, headers)["ai_pack_offers"] == []
    assert summary(client, receiver, headers)["assistant_details"]["pack_remaining"] == "500000"
    assert issue_pack(client, a, owner_a, body)["id"] == invoice_a["id"]
    assert client.post(route, headers=owner_a, json=pack_request()).status_code == 409


@pytest.mark.parametrize("tokens, reverse, expected", [
    ((700, 600), True, ("700", "500000")), ((700, 600), False, ("700", "500000")),
    ((2500, 700), True, ("0", "498800")), ((2500, 700), False, ("0", "498800")),
])
def test_reservations_consume_included_first_regardless_of_settlement_order(tariffs, monkeypatch, tokens, reverse, expected):
    client, _, a, _, owner, _, _ = tariffs
    monkeypatch.setenv("SAAS_AI_PACKS_ENABLED", "1")
    confirm_pack(client, a, issue_pack(client, a, owner, pack_request()))
    settle(client, reserve(client, a, 48000), 48000)
    barrier = Barrier(2)

    def reserve_concurrently(_):
        barrier.wait(timeout=10)
        return reserve(client, a, 3000)

    with ThreadPoolExecutor(max_workers=2) as executor:
        paths = list(executor.map(reserve_concurrently, range(2)))
    details = summary(client, a, owner)["assistant_details"]
    assert details["included_remaining"] == "0" and details["pack_remaining"] == "496000"
    calls = list(zip(paths, tokens))
    for path, used in reversed(calls) if reverse else calls:
        paid = settle(client, path, used)
        assert settle(client, path, used) == paid
        settle(client, path, used + 1, status=409)
    report = summary(client, a, owner)
    details = report["assistant_details"]
    assert (details["included_remaining"], details["pack_remaining"]) == expected
    assert report["assistant_budget"]["remaining"] == str(sum(map(int, expected)))
    assert report["assistant_budget"]["used"] == str(48000 + sum(tokens))


@pytest.mark.parametrize("legacy", [True, False])
def test_outstanding_holds_with_a_different_limit_block_only_new_pack_usage(tariffs, monkeypatch, legacy):
    client, clock, a, b, owner, other, _ = tariffs
    monkeypatch.setenv("SAAS_AI_PACKS_ENABLED", "1")
    settle(client, reserve(client, a, 46000), 46000)
    if legacy:
        event_id = uuid4()
        with session_scope(tenant_id=a) as session:
            session.execute(text("""
                INSERT INTO ai_usage_events (tenant_id, event_id, occurred_at, reserved_tokens, tokens, cost_microrubles)
                VALUES (:tenant, :event, :at, 3000, 0, 0)
            """), {"tenant": a, "event": event_id, "at": clock.instant})
        old = internal(a) + f"/ai-usage/reservations/{event_id}"
    else:
        assert client.put(internal(a) + "/plan", headers=OPERATOR, json={"plan": "pro"}).status_code == 200
        old = reserve(client, a, 3000)
        assert client.put(internal(a) + "/plan", headers=OPERATOR, json={"plan": "free"}).status_code == 200
    confirm_pack(client, a, issue_pack(client, a, owner, pack_request()))
    blocked = summary(client, a, owner)
    assert blocked["assistant_budget"]["remaining"] == "1000"
    assert blocked["assistant_details"]["pack_remaining"] == "500000"
    assert blocked["assistant_details"]["estimated_requests"] == "0"
    assert summary(client, b, other)["assistant_budget"]["remaining"] == "50000"
    original_month = clock.instant
    clock.instant = datetime(2028, 3, 1, tzinfo=timezone.utc)
    assert summary(client, a, owner)["assistant_budget"]["remaining"] == "550000"
    clock.instant = original_month
    path = internal(a) + "/ai-usage/reservations"
    retry = {"event_id": str(uuid4()), "max_tokens": 3000}
    assert client.post(path, headers=RUNTIME, json=retry).status_code == 429
    settle(client, reserve(client, a, 1000), 0)
    settle(client, old, 600)
    assert client.post(path, headers=RUNTIME, json=retry).status_code == 201
    settle(client, path + "/" + retry["event_id"], 2000)
    details = summary(client, a, owner)["assistant_details"]
    assert (details["included_remaining"], details["pack_remaining"]) == ("1400", "500000")


def test_package_holds_cross_month_and_zero_limit_preserves_balance(tariffs, monkeypatch):
    client, clock, a, _, owner, _, _ = tariffs
    monkeypatch.setenv("SAAS_AI_PACKS_ENABLED", "1")
    confirm_pack(client, a, issue_pack(client, a, owner, pack_request()))
    settle(client, reserve(client, a, 49500), 49500)
    held = reserve(client, a, 3000)
    assert summary(client, a, owner)["assistant_details"]["pack_remaining"] == "497500"
    clock.instant = datetime(2028, 3, 1, tzinfo=timezone.utc)
    assert summary(client, a, owner)["assistant_budget"] == {
        "limit": "50000", "used": "0", "reserved": "0", "remaining": "547500",
    }
    settle(client, held, 1700)
    details = summary(client, a, owner)["assistant_details"]
    assert (details["included_remaining"], details["pack_remaining"]) == ("50000", "498800")
    monkeypatch.setenv("SAAS_AI_FREE_TOKENS_PER_MONTH", "0")
    assert summary(client, a, owner)["assistant_budget"]["remaining"] == "0"
    assert summary(client, a, owner)["assistant_details"]["pack_remaining"] == "498800"
    assert client.post(internal(a) + "/ai-usage/reservations", headers=RUNTIME,
                       json={"event_id": str(uuid4()), "max_tokens": 1}).status_code == 403


def test_storefront_and_cabinet_share_budget_with_private_quota_errors(tariffs, monkeypatch):
    from src.core.api.sale_terms import SaleTermsRepository, ShopSaleSettings
    from test_sale_terms_acceptance import configured_sale

    client, _, a, b, owner, _, _ = tariffs
    host = {"Host": "a.example.test"}
    demo = {"Host": "b.example.test"}
    question = {"query": "Покажи рюкзак"}
    monkeypatch.setenv("AI_ASSISTANT_PROVIDER_KEY", "synthetic-unused")
    monkeypatch.setenv("AI_ASSISTANT_MODEL", "synthetic-model")
    monkeypatch.setenv("AI_ASSISTANT_DEMO_TENANT", b)
    monkeypatch.setenv("AI_ASSISTANT_DEMO_TOKENS_PER_MONTH", "6000")
    monkeypatch.setenv("SAAS_AI_FREE_TOKENS_PER_MONTH", "3000")
    monkeypatch.setenv("AGENT_PAYMENT_PROVIDER", "dev")
    assert client.get(SEARCH, headers=host).json() == {"enabled": False}
    assert client.get(SEARCH, headers=demo).json() == {"enabled": True}
    assert client.post(SEARCH, headers=host, json=question).status_code == 404
    monkeypatch.setenv("SAAS_STOREFRONT_AI_ENABLED", "1")
    assert client.get(SEARCH, headers=host).json() == {"enabled": True}
    root = home(a).removesuffix("/hosting") + "/assistant"
    assert client.put(root, headers=owner, json={"blocks": ["catalog"]}).status_code == 200

    async def modeled_response(tenant, _model, _query, _instructions, output):
        event = uuid4()
        ai_budget.reserve_budget(tenant, ai_budget.ReservationRequest(event_id=event, max_tokens=3000))
        ai_budget.settle_model_usage(tenant, event, tokens=3000, gitsell_credits=0)
        if output is SelectedTool:
            return SelectedTool(block="catalog", query=None, channel=None)
        assert output is storefront_assistant.SearchIntent
        return output(shopping=False, query=None, color=None, size=None, total_kopecks=None, quantity=1)

    monkeypatch.setattr(assistant_model, "run_model", modeled_response)
    assert client.post(root + "/ask", headers=owner, json={"text": "Покажи товары"}).status_code == 200
    exhausted = client.post(SEARCH, headers=host, json=question)
    assert exhausted.status_code == 429
    assert exhausted.json()["error"]["code"] == "ai_token_limit_reached"
    assert set(exhausted.json()["error"]) == {"code", "message", "trace_id"}
    assert client.post(SEARCH, headers=demo, json=question).status_code == 200

    item = uuid4().hex
    with session_scope(tenant_id=a) as session:
        params = {"tenant": a, "item": item}
        session.execute(text("INSERT INTO products (id, external_id, title, tenant_id) "
                             "VALUES (:item, :item, 'Test backpack', :tenant)"), params)
        session.execute(text("INSERT INTO offers (id, product_id, sku) VALUES (:item, :item, :item)"), params)
        session.execute(text("INSERT INTO prices (offer_id, price_type, amount, currency) "
                             "VALUES (:item, 'regular', 30, 'RUB')"), params)
        session.execute(text("INSERT INTO stocks (offer_id, warehouse_id, qty) VALUES (:item, 'main', 3)"), params)
        terms = SaleTermsRepository(session, a).publish(ShopSaleSettings.model_validate(configured_sale()), None)
    assert client.get("/api/v1/catalog/products", headers=host).status_code == 200
    order = client.post("/api/v1/orders", headers={**host, "Idempotency-Key": uuid4().hex}, json={
        "items": [{"offer_id": item, "qty": 1, "price": 30}], "total": 30,
        "guest_email": "buyer@example.test", "fulfillment_method": "pickup", "sale_terms_acceptance": {"version": terms.version},
    })
    assert order.status_code == 201, order.text
    monkeypatch.setenv("SAAS_AI_PACKS_ENABLED", "1")
    confirm_pack(client, a, issue_pack(client, a, owner, pack_request()))
    assert client.post(SEARCH, headers=host, json=question).status_code == 200
    assert summary(client, a, owner)["assistant_details"]["pack_remaining"] == "497000"
    monkeypatch.setenv("SAAS_AI_FREE_TOKENS_PER_MONTH", "0")
    assert client.get(SEARCH, headers=host).json() == {"enabled": False}
    assert client.post(SEARCH, headers=host, json=question).status_code == 404
    assert client.get(SEARCH, headers=demo).json() == {"enabled": True}


def test_old_free_limits_and_durable_threshold_notices(tariffs):
    client, clock, a, b, owner, other, _ = tariffs
    with session_scope(tenant_id=a) as session:
        session.execute(text("UPDATE tenants SET legacy_free_limits = true WHERE id = :tenant"), {"tenant": a})
    old = summary(client, a, owner)
    assert (old["orders_limit"], old["sku_limit"]) == (300, 3000)
    assert summary(client, b, other)["orders_limit"] == 100
    for count, token_spend in ((80, 40000), (20, 10000)):
        settle(client, reserve(client, b, token_spend), token_spend)
        with session_scope(tenant_id=b) as session:
            session.execute(text("""
                INSERT INTO orders (tenant_id, id, status, channel, created_at)
                SELECT :tenant, :prefix || CAST(n AS text), 'new', 'web', :at FROM generate_series(1, :count) AS n
            """), {"tenant": b, "prefix": uuid4().hex, "count": count, "at": clock.instant})
            hosting.record_notifications(session, b, clock.instant)
            hosting.record_notifications(session, b, clock.instant)
    report = client.get(internal(b) + "/hosting", headers=OPERATOR).json()
    assert sorted(notice["kind"] for notice in report["notifications"]) == [
        "ai_included_limit_reached", "ai_included_limit_warning", "order_limit_reached", "order_limit_warning",
    ]


def test_fully_used_included_limit_does_not_block_packs_after_plan_change(tariffs, monkeypatch):
    client, _, a, _, owner, _, _ = tariffs
    monkeypatch.setenv("SAAS_AI_PACKS_ENABLED", "1")
    confirm_pack(client, a, issue_pack(client, a, owner, pack_request()))
    assert client.put(internal(a) + "/plan", headers=OPERATOR, json={"plan": "pro"}).status_code == 200
    settle(client, reserve(client, a, 60000), 60000)
    prior = reserve(client, a, 3000)
    assert client.put(internal(a) + "/plan", headers=OPERATOR, json={"plan": "free"}).status_code == 200
    assert summary(client, a, owner)["assistant_budget"]["remaining"] == "500000"
    settle(client, reserve(client, a, 3000), 700)
    settle(client, prior, 2000)
    report = summary(client, a, owner)
    assert report["assistant_details"]["included_remaining"] == "0"
    assert report["assistant_details"]["pack_remaining"] == "499300"
    assert report["assistant_budget"]["used"] == "62700"


def test_schema_downgrade_rejects_losing_new_free_cohort(tariffs):
    _, _, a, b, _, _, _ = tariffs
    with session_scope(tenant_id=a) as session:
        session.execute(text("UPDATE tenants SET legacy_free_limits = true WHERE id = :tenant"), {"tenant": a})
        prior_revision = session.scalar(text("SELECT version_num FROM alembic_version"))
    with db._engine.connect() as connection:
        can_migrate = connection.scalar(text("""
            SELECT roles.rolsuper OR pg_get_userbyid(tbl.relowner) = current_user
            FROM pg_roles AS roles, pg_class AS tbl
            WHERE roles.rolname = current_user AND tbl.oid = 'ai_pack_invoices'::regclass
        """))
    if not can_migrate:
        pytest.skip("This test runs the migration owner's downgrade guard")
    migration = ScriptDirectory.from_config(Config("alembic.ini")).get_revision("0082_saas_tariff_packs").module
    with pytest.raises(DBAPIError, match="saas_tariff_cohort_required"):
        with db._engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
            raise AssertionError("Downgrade discarded new-shop quota flags")
    with session_scope(tenant_id=a) as session:
        state = session.execute(text("SELECT id, legacy_free_limits FROM tenants WHERE id IN (:a, :b)"),
                                {"a": a, "b": b}).all()
        assert dict(state) == {a: True, b: False}
        assert session.scalar(text("SELECT version_num FROM alembic_version")) == prior_revision


def test_pro_and_package_confirmation_race_for_one_bank_operation(tariffs, monkeypatch):
    client, _, a, b, _, owner_b, _ = tariffs
    monkeypatch.setenv("SAAS_AI_PACKS_ENABLED", "1")
    pack = issue_pack(client, b, owner_b, pack_request())
    pro = client.post(internal(a) + "/invoices", headers=OPERATOR, json={
        "external_number": f"SYNTH-{uuid4().hex}", "plan": "pro", "amount_kopecks": 29000,
        "period_start": "2028-02-01T00:00:00Z", "period_end": "2028-03-01T00:00:00Z",
    })
    assert pro.status_code == 200, pro.text
    pro_receipt = internal(a) + f"/invoices/{pro.json()['id']}/receipt"
    operation = uuid4().hex
    barrier = Barrier(2)

    def confirm(terms):
        url, amount = terms
        barrier.wait(timeout=10)
        return client.post(url, headers=OPERATOR, json={"bank_operation_id": operation, "amount_kopecks": amount})

    with ThreadPoolExecutor(max_workers=2) as executor:
        pro_result, pack_result = executor.map(confirm, ((pro_receipt, 29000), (receipt_path(b, pack), "29000")))
    assert sorted(result.status_code for result in (pro_result, pack_result)) == [200, 409]
    rejected = next(result for result in (pro_result, pack_result) if result.status_code == 409)
    assert rejected.json()["error"]["code"] == "bank_operation_already_recorded"
    assert summary(client, b, owner_b)["assistant_details"]["pack_remaining"] == (
        "500000" if pack_result.status_code == 200 else "0"
    )
