from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from src.core import db
from src.core.app import create_app


@pytest.fixture
def integration_shops(monkeypatch, setup_test_database):
    marker = uuid4().hex
    role = f"integration_test_{marker}"
    shop_a, shop_b = f"shop-a-{marker}", f"shop-b-{marker}"
    writer, reader, revoked = (f"{kind}-{marker}" for kind in ("writer", "reader", "revoked"))
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
        conn.exec_driver_sql(f"GRANT {role} TO CURRENT_USER")
        conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
        conn.exec_driver_sql(
            f"GRANT SELECT ON api_keys, tenants, orders, hosting_invoices, tenant_hosting_plans TO {role}"
        )
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE ON products, idempotency, exports, inbox_jobs TO {role}")
        conn.exec_driver_sql(f"GRANT USAGE ON SEQUENCE exports_id_seq, inbox_jobs_id_seq TO {role}")
        for shop in (shop_a, shop_b):
            conn.execute(text("INSERT INTO tenants (id, name) VALUES (:shop, :shop)"), {"shop": shop})
            conn.execute(text("SELECT set_config('app.tenant_id', :shop, true)"), {"shop": shop})
            conn.execute(
                text("INSERT INTO orders (id, tenant_id, status, channel) VALUES (:shop, :shop, 'new', 'web')"),
                {"shop": shop},
            )
        conn.execute(
            text("INSERT INTO api_keys (key, role, tenant_id, enabled) VALUES (:key, :role, :shop, :enabled)"),
            [
                {"key": writer, "role": "readwrite", "shop": shop_a, "enabled": True},
                {"key": reader, "role": "read", "shop": shop_b, "enabled": True},
                {"key": revoked, "role": "readwrite", "shop": shop_a, "enabled": False},
            ],
        )

    def use_role(session, transaction, connection):
        connection.exec_driver_sql(f"SET LOCAL ROLE {role}")

    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "saas")
    monkeypatch.setenv("API_KEYS", "local-key:readwrite")
    monkeypatch.setenv("TEST_TENANT_ID", shop_b)
    event.listen(db._SessionLocal, "after_begin", use_role)
    try:
        yield shop_a, shop_b, writer, reader, revoked
    finally:
        event.remove(db._SessionLocal, "after_begin", use_role)
        with db._engine.begin() as conn:
            for shop in (shop_a, shop_b):
                conn.execute(text("SELECT set_config('app.tenant_id', :shop, true)"), {"shop": shop})
                for table in ("products", "orders", "exports", "api_keys"):
                    conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :shop"), {"shop": shop})
                conn.execute(text("DELETE FROM tenants WHERE id = :shop"), {"shop": shop})
            conn.exec_driver_sql(f"DROP OWNED BY {role}")
            conn.exec_driver_sql(f"DROP ROLE {role}")


def test_registered_binding_controls_batches_and_exports(integration_shops):
    shop_a, shop_b, writer, reader, revoked = integration_shops
    client = TestClient(create_app())
    writer_headers = {"Authorization": f"Bearer {writer}", "X-Tenant-Id": shop_b}
    reader_headers = {"Authorization": f"Bearer {reader}", "X-Tenant-Id": shop_a}
    products = "/api/v1/products:batch"
    export = "/api/v1/orders/export"
    batch = [{"external_id": shop_a, "title": "Synthetic product"}]

    assert client.post(products, json=batch, headers={"X-Tenant-Id": shop_a}).status_code == 401
    for token in ("local-key", revoked):
        assert client.get(export, headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert client.post(products, json=batch, headers=reader_headers).status_code == 403
    response = client.post(products, json=batch, headers=writer_headers)
    assert response.status_code == 200 and response.json()["succeeded"] == 1
    assert response.headers["X-Tenant-Id"] == shop_a
    with db.session_scope(tenant_id=shop_a) as session:
        assert session.execute(
            text("SELECT tenant_id FROM products WHERE external_id = :id"), {"id": shop_a},
        ).scalars().all() == [shop_a]
    with db.session_scope(tenant_id=shop_b) as session:
        assert session.execute(
            text("SELECT id FROM orders WHERE id = :other"), {"other": shop_a},
        ).first() is None

    for headers, shop in ((writer_headers, shop_a), (reader_headers, shop_b)):
        response = client.get(export, headers=headers)
        assert response.status_code == 200
        assert {order["id"] for order in response.json()} == {shop}

    response = client.get(export, headers=writer_headers, params={"order_id": shop_a})
    assert response.status_code == 200 and [order["id"] for order in response.json()] == [shop_a]
    response = client.get(export, headers=writer_headers, params={"order_id": shop_b})
    assert response.status_code == 200 and response.json() == []

    assert client.post(f"{export}:enqueue", headers=reader_headers).status_code == 403
    response = client.post(f"{export}:enqueue", headers=writer_headers)
    assert response.status_code == 200
    download = f"/api/v1/internal/exports/{response.json()['export_id']}"
    response = client.get(download, headers=writer_headers)
    assert response.status_code == 200
    assert {order["id"] for order in response.json()} == {shop_a}
    assert client.get(download, headers=reader_headers).status_code == 404
    assert client.get(download, headers={"X-Tenant-Id": shop_a}).status_code == 401

    with db._engine.begin() as conn:
        conn.execute(text("UPDATE api_keys SET enabled = false WHERE key = :key"), {"key": writer})
        conn.execute(text("UPDATE tenants SET enabled = false WHERE id = :shop"), {"shop": shop_b})
    assert client.get(download, headers=writer_headers).status_code == 401
    assert client.get(export, headers=reader_headers).status_code == 401


def test_on_prem_uses_legacy_key_and_tenant_header(monkeypatch):
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "on-prem")
    monkeypatch.setenv("API_KEYS", "local-key:read")
    client = TestClient(create_app())
    headers = {"Authorization": "Bearer local-key", "X-Tenant-Id": "local"}
    response = client.get("/api/v1/orders/export", headers=headers)
    assert response.status_code == 200
    assert response.headers["X-Tenant-Id"] == "local"


def test_marketplace_statuses_are_monotonic_and_scoped(integration_shops):
    shop_a, shop_b, writer, reader, _ = integration_shops
    shipment, cancellation, other_channel = (uuid4().hex for _ in range(3))
    with db.session_scope(tenant_id=shop_a) as session:
        role = session.scalar(text("SELECT current_user"))
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT UPDATE ON orders TO {role}")
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE ON marketplace_order_observations TO {role}")
        conn.execute(text("""
            INSERT INTO orders (id, tenant_id, status, channel) VALUES (:order, :tenant, 'new', :channel)
        """), [
            {"order": shipment, "tenant": shop_a, "channel": "ozon"},
            {"order": cancellation, "tenant": shop_a, "channel": "ozon"},
            {"order": other_channel, "tenant": shop_a, "channel": "wildberries"},
        ])
        conn.execute(text("UPDATE orders SET channel = 'ozon' WHERE id = :id"), {"id": shop_b})

    client = TestClient(create_app())
    path = "/api/v1/orders/marketplace-statuses:batch"

    def apply(*observations, channel="ozon", key=writer):
        return client.patch(path, headers={"Authorization": f"Bearer {key}", "X-Tenant-Id": shop_b}, json={
            "channel": channel, "items": [{"id": order, "status": status} for order, status in observations],
        })

    assert apply((shipment, "delivered"), key=reader).status_code == 403
    assert apply((shipment, "delivered"), channel="web").status_code == 422
    assert apply((shipment, "shipped"), (shipment, "delivered")).status_code == 422
    response = apply((shipment, "delivered"), (cancellation, "cancelled"),
                     (other_channel, "delivered"), (shop_b, "cancelled"))
    assert response.status_code == 200, response.text
    assert response.json() == {"updated": 2, "unchanged": 0, "stale": 0, "missing": 2}

    query = text("SELECT updated_at FROM orders WHERE id = :id")
    with db.session_scope(tenant_id=shop_a) as session:
        changed_at = session.scalar(query, {"id": shipment})
    assert apply((shipment, "delivered"), (cancellation, "processing")).json() == {
        "updated": 0, "unchanged": 1, "stale": 1, "missing": 0,
    }
    assert apply((shipment, "cancelled")).json()["stale"] == 1
    with db.session_scope(tenant_id=shop_a) as session:
        assert session.scalar(query, {"id": shipment}) == changed_at
    assert apply((shipment, "partially_returned")).json()["updated"] == 1
    assert apply((shipment, "returned")).json()["updated"] == 1
    assert apply((shipment, "delivered")).json()["stale"] == 1
    with db.session_scope(tenant_id=shop_a) as session:
        rows = session.execute(text("""
            SELECT order_id, observed_status, outcome
            FROM marketplace_order_observations ORDER BY order_id
        """)).all()
        assert {tuple(row) for row in rows} == {
            (shipment, "delivered", "stale"), (cancellation, "processing", "stale"),
        }
    with db.session_scope(tenant_id=shop_b) as session:
        assert session.scalar(text("SELECT count(*) FROM marketplace_order_observations")) == 0

    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"REVOKE INSERT ON marketplace_order_observations FROM {role}")
    fail_write = TestClient(create_app(), raise_server_exceptions=False).patch(
        path, headers={"Authorization": f"Bearer {writer}"},
        json={"channel": "wildberries", "items": [{"id": other_channel, "status": "shipped"}]},
    )
    assert fail_write.status_code == 500
    with db.session_scope(tenant_id=shop_a) as session:
        assert session.scalar(text("SELECT status FROM orders WHERE id = :id"), {"id": other_channel}) == "new"
