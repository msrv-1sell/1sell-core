import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from src.core import db
from src.core.app import create_app
from src.core.repositories.access_tokens import AccessTokensRepository

FEED = "/api/v1/integrations/orders"
TIED = datetime(2025, 6, 1, 0, 0, 0, 123456, tzinfo=UTC)
LOWER = TIED - timedelta(seconds=1)


@pytest.fixture
def shops(monkeypatch, setup_test_database):
    marker = uuid4().hex
    shop_a, shop_b = f"erp-a-{marker}", f"erp-b-{marker}"
    role = f"erp_feed_{marker}"
    first, second, third, excluded, legacy, foreign = (
        f"{marker}-{name}" for name in ("a", "b", "c", "boundary", "legacy", "foreign")
    )
    offer, foreign_offer = f"offer-{shop_a}", f"offer-{shop_b}"
    keys = {kind: f"{kind}-{marker}" for kind in ("read", "readwrite", "write", "connector", "operator", "buyer")}
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "saas")
    monkeypatch.setenv("INTEGRATION_ORDERS_CURSOR_SECRET", "synthetic-cursor-key-for-integration-orders-tests")
    monkeypatch.setenv("BILLING_ADMIN_TOKEN", keys["operator"])
    monkeypatch.setenv("API_KEYS", "legacy-local-key:readwrite")
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({"other.example.test": shop_b}))

    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
        conn.exec_driver_sql(f"GRANT {role} TO CURRENT_USER")
        conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
        conn.exec_driver_sql(f"""
            GRANT SELECT ON tenants, api_keys, orders, order_items, agent_stock_reservations,
            agent_checkout_quotes TO {role}
        """)
        conn.exec_driver_sql(f"GRANT SELECT (tenant_id, order_id, shipping) ON order_deliveries TO {role}")
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE ON one_c_exchange_status TO {role}")
        for tenant_id, offer_id in ((shop_a, offer), (shop_b, foreign_offer)):
            params = {"tenant": tenant_id, "offer": offer_id}
            conn.execute(text("INSERT INTO tenants (id, name) VALUES (:tenant, :tenant)"), params)
            conn.execute(text("""
                INSERT INTO products (tenant_id, id, external_id, title) VALUES (:tenant, :tenant, :tenant, 'ERP fixture')
            """), params)
            conn.execute(text("INSERT INTO offers (id, product_id, sku) VALUES (:offer, :tenant, :offer)"), params)
            conn.execute(text("""
                INSERT INTO prices (offer_id, price_type, amount, currency) VALUES (:offer, 'regular', 999, 'CHF')
            """), params)
        conn.execute(text("""
            INSERT INTO api_keys (key, role, tenant_id, integration_source)
            VALUES (:key, :role, :tenant, :source)
        """), [
            {"key": keys["read"], "role": "read", "tenant": shop_a, "source": "1c"},
            {"key": keys["readwrite"], "role": "readwrite", "tenant": shop_b, "source": None},
            {"key": keys["write"], "role": "write", "tenant": shop_a, "source": None},
            {"key": keys["connector"], "role": "connector:ozon-test", "tenant": shop_a, "source": None},
        ])
        conn.execute(text("""
            INSERT INTO orders (id, tenant_id, status, channel, total, updated_at, guest_email, guest_phone)
            VALUES (:id, :tenant, 'new', :channel, :total, :updated_at, 'private@example.test', 'synthetic-phone')
        """), [
            {"id": first, "tenant": shop_a, "updated_at": TIED, "channel": "web", "total": "350.50"},
            {"id": second, "tenant": shop_a, "updated_at": TIED, "channel": "agent", "total": "12.30"},
            {"id": third, "tenant": shop_a, "updated_at": TIED + timedelta(seconds=1), "channel": None, "total": None},
            {"id": excluded, "tenant": shop_a, "updated_at": LOWER, "channel": "web", "total": None},
            {"id": legacy, "tenant": shop_a, "updated_at": None, "channel": "web", "total": None},
            {"id": foreign, "tenant": shop_b, "updated_at": TIED, "channel": "web", "total": "88.00"},
        ])
        conn.execute(text("""
            INSERT INTO order_items (order_id, tenant_id, offer_id, qty, price)
            VALUES (:order, :tenant, :offer, :qty, :price)
        """), [
            {"order": first, "tenant": shop_a, "offer": offer, "qty": "2.500", "price": "125.20"},
            {"order": first, "tenant": shop_a, "offer": offer, "qty": "0.001", "price": None},
            {"order": second, "tenant": shop_a, "offer": offer, "qty": "1.000", "price": "12.30"},
            {"order": foreign, "tenant": shop_b, "offer": foreign_offer, "qty": "1.000", "price": "88.00"},
            # A historical line with a mismatched tenant is invisible to Shop A.
            {"order": first, "tenant": shop_b, "offer": foreign_offer, "qty": "7.000", "price": "88.00"},
        ])
        conn.execute(text("""
            INSERT INTO agent_stock_reservations (order_id, tenant_id, currency, expires_at, state)
            VALUES (:id, :tenant, 'RUB', now() + interval '1 hour', 'consumed')
        """), {"id": first, "tenant": shop_a})
        conn.execute(text("""
            INSERT INTO agent_checkout_grants (id, tenant_id, buyer_id, token_hash, expires_at)
            VALUES (:id, :tenant, 123, :id, now() + interval '1 hour')
        """), {"id": marker, "tenant": shop_a})
        conn.execute(text("""
            INSERT INTO agent_checkout_quotes (id, grant_id, tenant_id, buyer_id, terms, expires_at, order_id)
            VALUES (:id, :id, :tenant, 123, '{"currency":"EUR"}', now() + interval '1 hour', :order)
        """), {"id": marker, "tenant": shop_a, "order": second})
    with db.session_scope(tenant_id=shop_a) as session:
        buyer = session.scalar(text("INSERT INTO users (email, is_confirmed) VALUES (:email, true) RETURNING id"),
                               {"email": f"{shop_a}@example.test"})
        AccessTokensRepository(session).create(buyer, keys["buyer"], datetime.now(UTC) + timedelta(hours=1))

    def use_role(session, transaction, connection):
        connection.exec_driver_sql(f"SET LOCAL ROLE {role}")

    event.listen(db._SessionLocal, "after_begin", use_role)
    try:
        yield {
            "a": shop_a, "b": shop_b, "keys": keys, "ids": (first, second, third), "foreign": foreign,
            "offer": offer, "foreign_offer": foreign_offer, "excluded": excluded,
        }
    finally:
        event.remove(db._SessionLocal, "after_begin", use_role)
        with db._engine.begin() as conn:
            for table in (
                "one_c_exchange_status", "agent_checkout_quotes", "agent_checkout_grants", "order_items",
                "agent_stock_reservations", "orders", "api_keys",
            ):
                conn.execute(text(f"DELETE FROM {table} WHERE tenant_id IN (:a, :b)"), {"a": shop_a, "b": shop_b})
            conn.execute(text("DELETE FROM prices WHERE offer_id IN (:a, :b)"), {"a": offer, "b": foreign_offer})
            conn.execute(text("DELETE FROM offers WHERE id IN (:a, :b)"), {"a": offer, "b": foreign_offer})
            conn.execute(text("DELETE FROM products WHERE tenant_id IN (:a, :b)"), {"a": shop_a, "b": shop_b})
            conn.execute(text("DELETE FROM tenants WHERE id IN (:a, :b)"), {"a": shop_a, "b": shop_b})
            conn.exec_driver_sql(f"DROP OWNED BY {role}")
            conn.exec_driver_sql(f"DROP ROLE {role}")


def bearer(shops, kind="read"):
    return {"Authorization": f"Bearer {shops['keys'][kind]}"}


def page(client, headers, **params):
    response = client.get(FEED, params=params, headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    payload = response.json()
    assert set(payload) == {"orders", "next_cursor", "watermark"}
    assert payload["watermark"].endswith("Z")
    return payload


def test_keyset_replays_orders_with_tied_timestamps_and_factual_amounts(shops):
    client = TestClient(create_app())
    headers = {
        **bearer(shops), "X-Tenant-Id": shops["b"], "Host": "other.example.test",
        "X-Forwarded-Host": "other.example.test", "X-User-Id": "123",
    }
    first = page(client, headers, updated_since=LOWER.isoformat(), limit=1)
    cursor = first["next_cursor"]
    assert isinstance(cursor, str)
    second = page(client, headers, cursor=cursor, limit=1, updated_since=LOWER.isoformat().replace("+00:00", "Z"))
    assert page(client, headers, cursor=cursor, limit=1) == second
    third = page(client, headers, cursor=second["next_cursor"], limit=1)
    assert third["next_cursor"] is None
    assert first["watermark"] == second["watermark"] == third["watermark"]
    initial, agent, historical = [order for p in (first, second, third) for order in p["orders"]]
    assert [initial["id"], agent["id"], historical["id"]] == list(shops["ids"])
    assert initial == {
        "id": shops["ids"][0], "status": "new", "channel": "web", "updated_at": "2025-06-01T00:00:00.123456Z",
        "total": "350.50", "currency": "RUB",
        "items": [
            {"offer_id": shops["offer"], "qty": "2.500", "price": "125.20"},
            {"offer_id": shops["offer"], "qty": "0.001", "price": None},
        ],
    }
    assert agent["currency"] == "EUR" and agent["total"] == "12.30"
    assert historical["currency"] is None and historical["total"] is None and historical["items"] == []
    assert page(client, headers, updated_since=LOWER.isoformat(), limit=1000)["orders"] == [initial, agent, historical]
    assert [order["id"] for order in page(client, headers)["orders"]] == [shops["excluded"], *shops["ids"]]
    other = page(client, {**bearer(shops, "readwrite"), "X-Tenant-Id": shops["a"]})
    assert [order["id"] for order in other["orders"]] == [shops["foreign"]]
    assert other["orders"][0]["items"] == [{"offer_id": shops["foreign_offer"], "qty": "1.000", "price": "88.00"}]
    empty = page(client, headers, updated_since=(TIED + timedelta(days=1)).isoformat())
    assert empty["orders"] == [] and empty["next_cursor"] is None


def test_changes_between_pages_are_seen_in_next_overlapping_pass(shops):
    client = TestClient(create_app())
    headers = bearer(shops)
    first = page(client, headers, updated_since=LOWER.isoformat(), limit=1)
    watermark = datetime.fromisoformat(first["watermark"])
    updated = watermark + timedelta(microseconds=1)
    with db._engine.begin() as conn:
        conn.execute(text("UPDATE orders SET status='packed', updated_at=:updated WHERE id=:id"),
                     {"id": shops["ids"][1], "updated": updated})
        conn.execute(text("""
            INSERT INTO orders (id, tenant_id, status, channel, updated_at)
            VALUES (:id, :tenant, 'new', 'web', :updated)
        """), {"id": shops["ids"][2] + "-fresh", "tenant": shops["a"], "updated": updated})
    rest = page(client, headers, cursor=first["next_cursor"])
    assert rest["watermark"] == first["watermark"] and rest["next_cursor"] is None
    assert [order["id"] for order in rest["orders"]] == [shops["ids"][2]]
    next_pass = page(client, headers, updated_since=(watermark - timedelta(minutes=2)).isoformat())
    assert [(order["id"], order["status"]) for order in next_pass["orders"]] == [
        (shops["ids"][1], "packed"), (shops["ids"][2] + "-fresh", "new"),
    ]


def test_rejects_foreign_or_invalid_cursor_and_unscoped_credentials(shops, monkeypatch):
    client = TestClient(create_app())
    reader = bearer(shops)
    cursor = page(client, reader, updated_since=LOWER.isoformat(), limit=1)["next_cursor"]
    modified = cursor[:-1] + ("0" if cursor[-1] != "0" else "1")
    for headers, params in (
        (reader, {"cursor": "malformed"}),
        (reader, {"cursor": modified}),
        (reader, {"cursor": ""}),
        (reader, {"cursor": "a" * 2048}),
        (reader, {"cursor": cursor, "updated_since": TIED.isoformat()}),
        (bearer(shops, "readwrite"), {"cursor": cursor, "updated_since": LOWER.isoformat()}),
    ):
        response = client.get(FEED, headers=headers, params=params)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_cursor"
    for updated_since in ("2025-06-01T03:00:00+03:00", "2025-06-01T00:00:00", "2025-02-30T00:00:00Z"):
        response = client.get(FEED, headers=reader, params={"updated_since": updated_since})
        assert response.status_code == 400 and response.json()["error"]["code"] == "invalid_updated_since"
    for limit in (0, 1001):
        assert client.get(FEED, headers=reader, params={"limit": limit}).status_code == 422

    forged = {"X-Tenant-Id": shops["a"], "X-User-Id": "123", "X-Role": "readwrite",
              "Cookie": "guest_token=synthetic-guest"}
    for headers in (forged, forged | bearer(shops, "buyer"), forged | bearer(shops, "operator"),
                    forged | {"Authorization": "Bearer legacy-local-key"}):
        assert client.get(FEED, headers=headers).status_code == 401
    for kind in ("write", "connector"):
        assert client.get(FEED, headers=forged | bearer(shops, kind)).status_code == 403
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "on-prem")
    monkeypatch.setenv("TEST_TENANT_ID", shops["b"])
    legacy = {"Authorization": "Bearer legacy-local-key", "X-Tenant-Id": shops["a"]}
    assert client.get(FEED, headers=legacy).status_code == 401
    assert client.get("/api/v1/orders/export", headers=legacy, params={"order_id": shops["ids"][0]}).status_code == 200
    assert [o["id"] for o in page(client, reader | {"X-Tenant-Id": shops["b"]})["orders"]][-1] == shops["ids"][-1]
    with db._engine.begin() as conn:
        conn.execute(text("UPDATE api_keys SET enabled=false WHERE key=:key"), {"key": shops["keys"]["read"]})
    assert client.get(FEED, headers=reader, params={"cursor": cursor}).status_code == 401
    monkeypatch.delenv("API_KEYS")
    assert client.get(FEED, headers=forged).status_code == 401


def test_one_c_orders_signal_and_legacy_routes_remain_compatible(shops, monkeypatch):
    client = TestClient(create_app())
    headers = bearer(shops)

    def diagnostics(tenant):
        with db.session_scope(tenant_id=tenant) as session:
            return session.execute(text("""
                SELECT operation, last_attempt_at, last_success_at, last_http_status FROM one_c_exchange_status
                WHERE tenant_id=:tenant ORDER BY operation
            """), {"tenant": tenant}).all()

    assert client.get("/api/v1/orders", headers=headers).status_code == 200
    legacy_orders, = diagnostics(shops["a"])
    assert legacy_orders.operation == "orders" and legacy_orders.last_http_status == 200
    assert client.get("/api/v1/orders/export", headers=headers).status_code == 200
    orders, export = diagnostics(shops["a"])
    assert orders == legacy_orders and export.operation == "orders_export" and export.last_http_status == 200
    page(client, headers)
    orders, legacy_export = diagnostics(shops["a"])
    assert orders.operation == "orders" and orders.last_success_at > legacy_orders.last_success_at
    assert legacy_export == export
    assert client.get(FEED, headers=headers, params={"cursor": "bad"}).status_code == 400
    rejected, export_after = diagnostics(shops["a"])
    assert rejected.last_attempt_at > orders.last_attempt_at and rejected.last_http_status == 400
    assert rejected.last_success_at == orders.last_success_at and export_after == export
    page(client, bearer(shops, "readwrite"))
    assert diagnostics(shops["b"]) == []
    monkeypatch.delenv("INTEGRATION_ORDERS_CURSOR_SECRET")
    assert client.get(FEED, headers=headers).status_code == 503
    assert client.get("/api/v1/orders/export", headers=headers).status_code == 200
