from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.core import db
from src.core.app import create_app
from test_tenant_integration_access import integration_shops  # noqa: F401


JOBS = "/internal/v1/jobs"


@pytest.fixture
def job_setup(integration_shops, monkeypatch):
    shop, other, writer, _, _ = integration_shops
    keys = {name: uuid4().hex for name in ("mock", "ozon", "foreign")}
    credentials = ("operator", uuid4().hex)
    monkeypatch.setenv("CORE_OPERATOR_PASSWORD", credentials[1])
    monkeypatch.setenv("ENV", "production")
    with db.session_scope(tenant_id=shop) as session:
        role = session.scalar(text("SELECT current_user"))
    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE ON connector_jobs TO {role}")
        conn.execute(text("""
            INSERT INTO api_keys (key, role, tenant_id, enabled)
            VALUES (:key, :role, :tenant, true)
        """), [
            {"key": keys["mock"], "role": "connector:mock", "tenant": shop},
            {"key": keys["ozon"], "role": "connector:ozon", "tenant": shop},
            {"key": keys["foreign"], "role": "connector:mock", "tenant": other},
        ])
    return TestClient(create_app()), credentials, shop, other, {**keys, "writer": writer}


def header(key):
    return {"Authorization": f"Bearer {key}"}


def submission(tenant, *, attempts=5, channel="mock"):
    return {"tenant_id": tenant, "channel": channel, "type": "pull_orders", "request_key": uuid4().hex,
            "max_attempts": attempts, "payload": {"watermark": "test"}}


def ack(client, key, job, *, claim_id=None):
    return client.post(f"{JOBS}/{job['id']}/ack", headers=header(key), json={
        "claim_id": str(claim_id or uuid4()), "expected_attempt": job["attempt"],
    })


def finish(client, key, lease, outcome, **data):
    return client.post(f"{JOBS}/{lease['id']}/result", headers=header(key), json={
        "claim_id": lease["claim_id"], "attempt": lease["attempt"], "outcome": outcome, "data": data,
    })


def elapse(job_id):
    with db._engine.begin() as conn:
        conn.execute(text("""
            UPDATE connector_jobs SET lease_end = clock_timestamp() - interval '1 minute',
                not_before = clock_timestamp() - interval '1 minute' WHERE id = :id
        """), {"id": job_id})


def test_job_claim_and_result_are_atomic_and_scoped(job_setup):
    client, operator, shop, other, keys = job_setup
    body = submission(shop)
    assert client.post(JOBS, json=body).status_code == 401
    assert client.get(JOBS).status_code == 401
    assert client.get(JOBS, headers=header(keys["writer"])).status_code == 403
    assert client.get("/api/v1/orders/export", headers=header(keys["mock"])).status_code == 403
    assert client.post(JOBS, auth=operator, json={**body, "request_key": "bad\x00key"}).status_code == 422
    assert client.post(JOBS, auth=operator, json={**body, "payload": {"nested": ["bad\x00value"]}}).status_code == 422

    response = client.post(JOBS, auth=operator, json=body)
    assert response.status_code == 201, response.text
    job = response.json()
    replay = client.post(JOBS, auth=operator, json=body)
    assert replay.status_code == 200 and replay.json()["id"] == job["id"]
    assert client.post(JOBS, auth=operator, json={**body, "payload": {"watermark": "different"}}).status_code == 409
    assert client.post(JOBS, auth=operator, json={**body, "tenant_id": other}).status_code == 201
    assert client.post(JOBS, auth=operator, json={**body, "channel": "ozon"}).status_code == 201
    for denied in (keys["foreign"], keys["ozon"]):
        assert ack(client, denied, job).status_code == 404
    listing = client.get(JOBS, headers={**header(keys["mock"]), "X-Tenant-Id": other})
    assert listing.json() == [job]
    assert listing.headers["X-Tenant-Id"] == shop
    assert listing.headers["X-Connector-Channel"] == "mock"
    assert listing.headers["Cache-Control"] == "no-store"

    claim_ids = [uuid4() for _ in range(4)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda token: ack(client, keys["mock"], job, claim_id=token), claim_ids))
    assert sorted(result.status_code for result in responses) == [200, 409, 409, 409]
    first = next(result.json() for result in responses if result.status_code == 200)
    assert first["attempt"] == 1
    assert ack(client, keys["mock"], job, claim_id=first["claim_id"]).json() == first
    assert client.get(JOBS, headers=header(keys["mock"])).json() == []

    elapse(job["id"])
    assert finish(client, keys["mock"], first, "succeeded").status_code == 409
    assert ack(client, keys["mock"], job).status_code == 409
    candidate, = client.get(JOBS, headers=header(keys["mock"])).json()
    second = ack(client, keys["mock"], candidate).json()
    assert second["attempt"] == 2
    assert finish(client, keys["mock"], first, "succeeded").status_code == 409
    done = finish(client, keys["mock"], second, "succeeded", transferred=1)
    assert done.status_code == 200 and done.json()["status"] == "succeeded"
    assert finish(client, keys["mock"], second, "succeeded", transferred=1).json() == done.json()
    assert finish(client, keys["mock"], second, "succeeded", transferred=2).status_code == 409
    assert client.get(JOBS, headers=header(keys["mock"])).json() == []


def test_backoff_and_dead_letters_including_worker_crash(job_setup):
    client, operator, shop, _, keys = job_setup
    key = keys["mock"]
    retry_job = client.post(JOBS, auth=operator, json=submission(shop, attempts=2)).json()
    first = ack(client, key, retry_job).json()
    retry = finish(client, key, first, "retry", code="temporarily_unavailable")
    assert retry.status_code == 200 and retry.json()["status"] == "retry_scheduled"
    assert finish(client, key, first, "retry", code="temporarily_unavailable").json() == retry.json()
    assert client.get(JOBS, headers=header(key)).json() == []
    assert ack(client, key, first).status_code == 409
    elapse(retry_job["id"])
    second = ack(client, key, first).json()
    exhausted = finish(client, key, second, "retry", code="temporarily_unavailable").json()
    assert exhausted["status"] == "failed"

    crash_job = client.post(JOBS, auth=operator, json=submission(shop, attempts=1)).json()
    crash = ack(client, key, crash_job).json()
    elapse(crash_job["id"])
    assert ack(client, key, crash).status_code == 409
    assert finish(client, key, crash, "succeeded").status_code == 409
    assert client.get(JOBS, headers=header(key)).json() == []

    dead_path = f"{JOBS}/dead-letter/{shop}/mock"
    assert client.get(dead_path, headers=header(key)).status_code == 401
    dead = client.get(dead_path, auth=operator).json()
    assert {row["id"]: row["reason"] for row in dead} == {
        crash_job["id"]: "lease_expired", retry_job["id"]: "worker_reported",
    }
    assert client.get(f"{JOBS}/dead-letter/{shop}/ozon", auth=operator).json() == []


def test_required_keeps_the_confirmed_job_lease(job_setup, monkeypatch):
    client, operator, shop, _, keys = job_setup
    old = {**submission(shop), "type": "push_statuses"}
    created = client.post(JOBS, auth=operator, json=old)
    assert created.status_code == 201
    task = created.json()
    lease = ack(client, keys["mock"], task).json()
    monkeypatch.setenv("SAAS_LEGAL_MODE", "required")
    monkeypatch.delenv("SAAS_LEGAL_STORES", raising=False)
    for task_type in ("push_statuses", "pull_orders", "publish_catalog"):
        attempted = client.post(JOBS, auth=operator, json={**submission(shop), "type": task_type})
        assert attempted.status_code == 403 and attempted.json()["error"]["code"] == "store_legal_unavailable"
    assert finish(client, keys["mock"], lease, "succeeded").json()["status"] == "succeeded"
