"""Optimistic ERP status updates against a real PostgreSQL database."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from test_integration_orders import LOWER, TIED, bearer, page, shops  # noqa: F401

from src.core import db
from src.core.app import create_app

PATH = "/api/v1/orders/statuses:batch"
EXACT = TIED.isoformat()
STALE = (TIED - timedelta(microseconds=1)).isoformat()
ACCEPTED = {"succeeded": 1, "failed": 0, "errors": None}


def update(order, status, version=EXACT):
    return {"id": order, "status": status, "expected_updated_at": version}


def error(index, code):
    return {"index": index, "code": code, "message": f"order_{code}", "details": None}


def state(order):
    with db._engine.begin() as conn:
        return conn.execute(text("""
            SELECT status, updated_at, xmin::text FROM orders WHERE id=:id
        """), {"id": order}).one()


@pytest.fixture
def status_client(shops):  # noqa: F811
    with db.session_scope(tenant_id=shops["a"]) as session:
        role = session.scalar(text("SELECT current_user"))
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT UPDATE ON orders TO {role}")
    return TestClient(create_app()), shops, {**bearer(shops, "write"), "X-Tenant-Id": shops["b"]}


def test_order_feed_version_roundtrip_and_retry_without_write(status_client):
    client, stores, headers = status_client
    first = page(client, bearer(stores), updated_since=LOWER.isoformat(), limit=1)["orders"][0]
    assert first["updated_at"] == "2025-06-01T00:00:00.123456Z"
    order = first["id"]
    payload = [update(order, "packed", first["updated_at"])]
    response = client.patch(PATH, headers=headers, json=payload)
    assert response.status_code == 200 and response.json() == ACCEPTED
    changed = state(order)
    assert changed.status == "packed" and changed.updated_at > TIED
    assert client.patch(PATH, headers=headers, json=payload).json() == ACCEPTED
    assert state(order) == changed  # Includes xmin, even a timestamp-preserving UPDATE would differ.
    stale = client.patch(PATH, headers=headers, json=[update(order, "shipped")])
    assert stale.status_code == 200 and stale.json() == {
        "succeeded": 0, "failed": 1, "errors": [error(0, "version_conflict")],
    }
    assert state(order) == changed
    legacy = [{"id": order, "status": "vendor-status", "tracking": "ignored"}]
    assert client.patch(PATH, headers=headers, json=legacy).json() == ACCEPTED
    assert state(order).status == "vendor-status"


def test_order_version_partial_batch_isolation_and_duplicate_ids(status_client):
    client, stores, headers = status_client
    first, second, external = stores["ids"]
    with db._engine.begin() as conn:
        conn.execute(text("UPDATE orders SET channel='custom-channel' WHERE id=:id"), {"id": external})
    protected = {order: state(order) for order in (stores["foreign"], external, first)}
    payload = [
        update(first, "packed", STALE),
        update(second, "scheduled-for-delivery"),
        update(stores["foreign"], "new"),
        update(external, "new"),
        update("missing", "new"),
        update(second, "scheduled-for-delivery"),
        update(second, "cancelled"),
    ]
    assert client.patch(PATH, json=payload, headers=bearer(stores)).status_code == 403
    response = client.patch(PATH, json=payload, headers=headers)
    assert response.status_code == 200 and response.json() == {
        "succeeded": 2, "failed": 5, "errors": [
            error(0, "version_conflict"), error(2, "not_found"), error(3, "not_found"),
            error(4, "not_found"), error(6, "version_conflict"),
        ],
    }
    assert state(second).status == "scheduled-for-delivery"
    assert protected == {order: state(order) for order in protected}


def test_order_version_rejects_malformed_input_before_any_write(status_client):
    client, stores, headers = status_client
    first, second, _ = stores["ids"]
    unchanged = state(first), state(second)
    invalid = [None, "", 42, "2025-06-01", "2025-06-01T00:00:00", "2025-06-01T07:00:00.123456+07:00",
               "2025-06-01T00:00:00.1234560Z", "2025-06-31T00:00:00Z"]
    updates = [update(second, "shipped", version) for version in invalid]
    updates.extend(update(second, status) for status in ("", "  ", "x" * 33, "bad\x00status", "bad\nstatus"))
    for entry in updates:
        response = client.patch(PATH, json=[update(first, "packed"), entry], headers=headers)
        assert response.status_code == 422, response.text
    assert (state(first), state(second)) == unchanged
    assert client.patch(PATH, json=[update(first, "я" * 32)], headers=headers).json() == ACCEPTED


def test_reversed_concurrent_batches_only_one_writer_per_version(status_client):
    client, stores, headers = status_client
    ids = stores["ids"][:2]
    barrier = Barrier(2)

    def send(status, batch):
        barrier.wait(timeout=10)
        response = client.patch(PATH, json=[update(order, status) for order in batch], headers=headers)
        assert response.status_code == 200
        return status, response.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        sent = [pool.submit(send, "shipped", ids), pool.submit(send, "cancelled", ids[::-1])]
        results = sorted((job.result(timeout=15) for job in sent), key=lambda item: item[1]["failed"])
    assert results[0][1] == {"succeeded": 2, "failed": 0, "errors": None}
    assert results[1][1] == {
        "succeeded": 0, "failed": 2, "errors": [error(0, "version_conflict"), error(1, "version_conflict")],
    }
    for order in ids:
        row = state(order)
        assert row.status == results[0][0] and row.updated_at > TIED
