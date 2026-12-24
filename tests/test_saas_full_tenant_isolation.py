import json

from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core import db
from src.core.app import create_app
from src.core.media_config import media_config
from src.core.services.inbox_worker import InboxWorker
from test_tenant_integration_access import integration_shops  # noqa: F401


def test_verified_storefronts_and_tenant_cache(integration_shops, monkeypatch):
    shop_a, shop_b, writer, _, _ = integration_shops
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({
        "a.example.test": shop_a, "b.example.test": shop_b,
    }))
    with db.session_scope(tenant_id=shop_a) as session:
        role = session.scalar(text("SELECT current_user"))
        assert session.execute(text("""
            SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user
        """)).one() == (False, False)
    with db._engine.begin() as conn:
        conn.exec_driver_sql(
            f"GRANT SELECT ON offers, prices, stocks, categories TO {role}"
        )
    client = TestClient(create_app())
    catalog = "/api/v1/catalog/products"
    headers_a = {"Host": "a.example.test", "X-Tenant-Id": shop_b}
    headers_b = {"Host": "b.example.test", "X-Tenant-Id": shop_a}
    empty_a = client.get(catalog, headers=headers_a)
    empty_b = client.get(catalog, headers=headers_b)
    assert empty_a.status_code == empty_b.status_code == 200
    assert empty_a.json() == empty_b.json() == []
    assert empty_a.headers["ETag"] != empty_b.headers["ETag"]

    response = client.post(
        "/api/v1/products:batch",
        headers={"Authorization": f"Bearer {writer}"},
        json=[{"external_id": shop_a, "title": "Synthetic catalog item"}],
    )
    assert response.status_code == 200 and response.json()["succeeded"] == 1
    assert [row["title"] for row in client.get(catalog, headers=headers_a).json()] == ["Synthetic catalog item"]
    assert client.get(catalog, headers=headers_b).json() == []
    assert client.get(catalog, headers={"X-Forwarded-Host": "a.example.test"}).status_code == 404

    with db._engine.begin() as conn:
        conn.execute(text("UPDATE tenants SET enabled = false WHERE id = :shop"), {"shop": shop_a})
    assert client.get(catalog, headers=headers_a).status_code == 404


def test_catalog_batches_and_replay_are_tenant_scoped(integration_shops):
    shop_a, shop_b, writer, reader, _ = integration_shops
    with db.session_scope(tenant_id=shop_a) as session:
        role = session.scalar(text("SELECT current_user"))
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE ON offers, prices, stocks TO {role}")
        conn.exec_driver_sql(f"GRANT SELECT ON unf_stock_guards TO {role}")
        conn.exec_driver_sql(f"GRANT USAGE ON SEQUENCE prices_id_seq, stocks_id_seq TO {role}")
        conn.execute(text("UPDATE api_keys SET role = 'readwrite' WHERE key = :key"), {"key": reader})

    client = TestClient(create_app())
    headers_a = {"Authorization": f"Bearer {writer}", "X-Tenant-Id": shop_b, "Idempotency-Key": "same"}
    headers_b = {"Authorization": f"Bearer {reader}", "X-Tenant-Id": shop_a, "Idempotency-Key": "same"}
    batches = {
        "offers": {"id": shop_a, "product_id": shop_a, "sku": "shared"},
        "prices": {"offer_id": shop_a, "price_type": "regular", "amount": 10},
        "stocks": {"offer_id": shop_a, "warehouse_id": "main", "qty": 2},
    }
    try:
        for shop, headers in ((shop_a, headers_a), (shop_b, headers_b)):
            response = client.post(
                "/api/v1/products:batch", headers=headers,
                json=[{"id": shop, "external_id": "shared", "title": shop}],
            )
            assert response.status_code == 200 and response.json()["succeeded"] == 1, response.text
        for collection, item in batches.items():
            url = f"/api/v1/{collection}:batch"
            own_response = client.post(url, headers=headers_a, json=[item])
            assert own_response.status_code == 200 and own_response.json()["succeeded"] == 1, own_response.text
            other_response = client.post(url, headers=headers_b, json=[item])
            assert other_response.status_code == 200 and other_response.json()["failed"] == 1, other_response.text
            assert client.post(url, headers=headers_a, json=[item]).json() == own_response.json()
        with db.session_scope(tenant_id=shop_b) as session:
            for collection in batches:
                assert session.scalar(text(f"SELECT count(*) FROM {collection}")) == 0
    finally:
        with db._engine.begin() as conn:
            conn.execute(text("SELECT set_config('app.tenant_id', :shop, true)"), {"shop": shop_a})
            conn.execute(text("DELETE FROM stocks WHERE offer_id = :shop"), {"shop": shop_a})
            conn.execute(text("DELETE FROM prices WHERE offer_id = :shop"), {"shop": shop_a})
            conn.execute(text("DELETE FROM offers WHERE id = :shop"), {"shop": shop_a})
            for shop in (shop_a, shop_b):
                conn.execute(text("SELECT set_config('app.tenant_id', :shop, true)"), {"shop": shop})
                conn.execute(text("DELETE FROM idempotency WHERE tenant_id = :shop"), {"shop": shop})


def test_owned_payments_and_jobs(integration_shops):
    shop_a, shop_b, *_ = integration_shops
    with db.session_scope(tenant_id=shop_a) as session:
        role = session.scalar(text("SELECT current_user"))
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, DELETE ON payments TO {role}")

    try:
        with db.session_scope(tenant_id=shop_a) as session:
            session.execute(text("""
                INSERT INTO payments (id, order_id, status, amount, provider, currency)
                VALUES (:id, :id, 'created', 10, 'dev', 'RUB')
            """), {"id": shop_a})
        with db.session_scope(tenant_id=shop_b) as session:
            assert session.scalar(text("SELECT count(*) FROM payments WHERE id = :id"), {"id": shop_a}) == 0
            assert session.execute(text("DELETE FROM payments WHERE id = :id"), {"id": shop_a}).rowcount == 0

        handled = []
        worker_a = InboxWorker({"acceptance": handled.append}, tenant_id=shop_a)
        worker_b = InboxWorker({"acceptance": handled.append}, tenant_id=shop_b)
        worker_a.enqueue("acceptance", {"tenant_id": shop_b, "item": "A"})
        worker_b.enqueue("acceptance", {"tenant_id": shop_a, "item": "B"})
        assert worker_b.run_once() == 1
        assert handled == [{"tenant_id": shop_b, "item": "B"}]
        assert worker_a.run_once() == 1
        assert handled[-1] == {"tenant_id": shop_a, "item": "A"}
    finally:
        with db._engine.begin() as conn:
            for shop in (shop_a, shop_b):
                conn.execute(text("SELECT set_config('app.tenant_id', :shop, true)"), {"shop": shop})
                conn.execute(text("DELETE FROM payments WHERE id = :shop"), {"shop": shop})
                conn.execute(text("DELETE FROM inbox_jobs WHERE tenant_id = :shop"), {"shop": shop})


def test_media_namespace_uses_store_owner(integration_shops, tmp_path, monkeypatch):
    shop_a, shop_b, writer, _, _ = integration_shops
    monkeypatch.setenv("SAAS_VERIFIED_DOMAINS", json.dumps({
        "a.example.test": shop_a, "b.example.test": shop_b,
    }))
    monkeypatch.setattr(media_config, "backend", "local")
    monkeypatch.setattr(media_config, "local_path", str(tmp_path))
    client = TestClient(create_app())
    integration = {"Authorization": f"Bearer {writer}", "X-Tenant-Id": shop_b}
    response = client.post("/admin/media/upload-url", headers=integration, json={"filename": "test.png"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["public_url"].startswith("https://a.example.test/media/")
    path = tmp_path / data["object_key"]
    path.parent.mkdir(parents=True)
    path.write_bytes(b"synthetic-image")

    route = f"/media/{data['object_key']}"
    assert client.get(route, headers={"Host": "a.example.test"}).content == b"synthetic-image"
    assert client.get(route, headers={"Host": "b.example.test", "X-Tenant-Id": shop_a}).status_code == 404
    assert client.get(f"/admin/media/info/{data['object_key']}", headers=integration).status_code == 200
