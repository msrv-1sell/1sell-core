import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core.app import create_app
from src.core.db import session_scope
from src.core.repositories.access_tokens import AccessTokensRepository


pytestmark = pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="DB tests are optional")
ORDERS = "/api/v1/orders"


@pytest.fixture
def local_orders(monkeypatch):
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "on-prem")
    monkeypatch.setenv("ENV", "production")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("API_KEYS", raising=False)
    monkeypatch.delenv("TEST_TENANT_ID", raising=False)
    tenants = [f"replay-{uuid4().hex}" for _ in range(2)]
    tokens = [token_urlsafe(32) for _ in range(2)]
    with session_scope() as session:
        expiry = datetime.now(timezone.utc) + timedelta(minutes=10)
        for user, token in zip((123, 456), tokens):
            AccessTokensRepository(session).create(user, token, expiry)
        for tenant in tenants:
            session.execute(text("INSERT INTO tenants (id, name) VALUES (:id, :id)"), {"id": tenant})
    for tenant in tenants:
        with session_scope(tenant_id=tenant) as session:
            session.execute(text("""
                INSERT INTO products (id, external_id, title, tenant_id)
                VALUES (:id,:id,'Synthetic product',:id)
            """), {"id": tenant})
            session.execute(text("INSERT INTO offers (id, product_id, sku) VALUES (:id,:id,:id)"), {"id": tenant})
            session.execute(text("""
                INSERT INTO prices (offer_id, price_type, amount, currency) VALUES (:id,'regular',19.99,'RUB')
            """), {"id": tenant})
            session.execute(text("INSERT INTO stocks (offer_id, warehouse_id, qty) VALUES (:id,'main',4)"), {"id": tenant})
    yield TestClient(create_app()), tenants, tokens


def headers(tenant, key, *, buyer=None, guest=None):
    request_headers = {"X-Tenant-Id": tenant, "Idempotency-Key": key}
    if buyer is not None:
        request_headers["Authorization"] = f"Bearer {buyer}"
    if guest is not None:
        request_headers["X-Guest-Order-Session"] = guest
    return request_headers


def order(tenant):
    return {"items": [{"offer_id": tenant, "qty": 1}], "guest_email": "contact@example.com"}


def assert_private_conflict(response, created):
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "order_idempotency_conflict"
    assert created["id"] not in response.text
    assert "contact@example.com" not in response.text


@pytest.mark.parametrize("as_guest", [False, True])
def test_concurrent_generated_order_replays_with_bound_identity(local_orders, as_guest):
    client, (tenant, other_tenant), (buyer, other_buyer) = local_orders
    key = uuid4().hex
    request = headers(tenant, key, guest=token_urlsafe(32)) if as_guest else headers(tenant, key, buyer=buyer)
    body = order(tenant)
    gate = Barrier(2)

    def submit():
        gate.wait(timeout=5)
        return client.post(ORDERS, headers=request, json=body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = [pool.submit(submit), pool.submit(submit)]
        first, repeat = [response.result(timeout=15) for response in responses]
    assert first.status_code == repeat.status_code == 201
    created = first.json()
    assert repeat.json() == created
    assert repeat.headers["Cache-Control"] == "private, no-store"
    with session_scope(tenant_id=tenant) as session:
        assert session.scalar(text("SELECT count(*) FROM orders WHERE tenant_id=:tenant"), {"tenant": tenant}) == 1

    changed = client.post(ORDERS, headers=request, json={**body, "total": 20})
    assert_private_conflict(changed, created)
    if as_guest:
        wrong = client.post(ORDERS, headers=headers(tenant, key, guest=token_urlsafe(32)), json=body)
        assert_private_conflict(wrong, created)
        assert_private_conflict(client.post(ORDERS, headers=headers(tenant, key), json=body), created)
    else:
        assert_private_conflict(
            client.post(ORDERS, headers={**headers(tenant, key), "X-User-Id": "123"}, json=body), created,
        )
        different_buyer = client.post(ORDERS, headers=headers(tenant, key, buyer=other_buyer), json=body)
        assert different_buyer.status_code == 201 and different_buyer.json()["id"] != created["id"]
        assert client.get(f"{ORDERS}/{created['id']}", headers=headers(tenant, key, buyer=other_buyer)).status_code == 404
    elsewhere = headers(other_tenant, key, buyer=buyer, guest=request.get("X-Guest-Order-Session"))
    different_shop = client.post(ORDERS, headers=elsewhere, json=order(other_tenant))
    assert different_shop.status_code == 201 and different_shop.json()["id"] != created["id"]


def test_guest_key_without_session_and_invalid_bearer(local_orders):
    client, (tenant, _), _ = local_orders
    request = headers(tenant, uuid4().hex)
    body = order(tenant)
    first = client.post(ORDERS, headers=request, json=body)
    assert first.status_code == 201
    assert_private_conflict(client.post(ORDERS, headers=request, json=body), first.json())
    invalid = client.post(ORDERS, headers=headers(tenant, uuid4().hex, buyer=token_urlsafe(32)), json=body)
    assert invalid.status_code == 401
    with session_scope(tenant_id=tenant) as session:
        assert session.scalar(text("SELECT count(*) FROM orders WHERE tenant_id=:tenant"), {"tenant": tenant}) == 1


@pytest.mark.parametrize("as_guest", [False, True])
def test_generated_order_compatibility_with_legacy_rows(local_orders, as_guest):
    client, (tenant, _), (buyer, _) = local_orders
    key = uuid4().hex
    request = headers(tenant, key, buyer=None if as_guest else buyer)
    body = order(tenant)
    previous_id = f"order-{uuid4().hex[:12]}"
    # The explicit-ID branch writes the same signature as the old generated-ID branch.
    seeded = client.post(ORDERS, headers=request, json={**body, "id": previous_id})
    assert seeded.status_code == 201
    if as_guest:
        request["X-Guest-Order-Session"] = token_urlsafe(32)
    repeat = client.post(ORDERS, headers=request, json=body)
    if as_guest:
        assert_private_conflict(repeat, seeded.json())
    else:
        assert repeat.status_code == 201 and repeat.json() == seeded.json()
        assert_private_conflict(client.post(ORDERS, headers=request, json={**body, "status": "delivered"}), seeded.json())


def test_integration_key_preserves_imported_order_fields(local_orders, monkeypatch):
    client, (tenant, _), _ = local_orders
    credential = token_urlsafe(32)
    monkeypatch.setenv("API_KEYS", f"{credential}:readwrite")
    request = headers(tenant, uuid4().hex, buyer=credential)
    body = {**order(tenant), "status": "processing", "channel": "import-049", "total": 20}
    first = client.post(ORDERS, headers=request, json=body)
    assert first.status_code == 201
    assert {field: first.json()[field] for field in ("status", "channel", "total")} == {
        "status": "processing", "channel": "import-049", "total": 20,
    }
    repeat = client.post(ORDERS, headers=request, json=body)
    assert repeat.status_code == 201 and repeat.json() == first.json()
    assert client.post(ORDERS, headers={**request, "Authorization": "Bearer invalid"}, json=body).status_code == 401
