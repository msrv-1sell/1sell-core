from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import time
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from src.core import db
from src.core.db import session_scope
from src.core.repositories.connector_jobs import ConnectorJobsRepository
from src.core.services import seller_agent
from test_seller_agent_access import mcp, saas as saas, seller_stores as seller_stores


CHANNEL = "ozon-sandbox"
SCOPE = {"channel": CHANNEL}
BLOCKS = {"blocks": ["sync", "sync_retry"]}
TOOL = "preview_sync_retry"
PAYLOAD = {
    "operation": "sync_statuses", "seller_id": "synthetic-binding-123",
    "since": "2026-03-10T07:00:00+07:00", "until": "2026-03-11T00:00:00+00:00",
}


def _assistant(tenant):
    return f"/api/v1/seller/shops/{tenant}/assistant"


def _job(tenant, *, channel=CHANNEL, status="failed", payload=None, job_type="pull_orders", reason="provider_or_core_unavailable"):
    with session_scope(tenant_id=tenant) as session:
        queue = ConnectorJobsRepository(session, tenant, channel)
        row, created = queue.enqueue(uuid4().hex, job_type, PAYLOAD if payload is None else payload, 3)
        assert created
        job_id = row["id"]
        if status != "pending":
            session.execute(text("""
                UPDATE connector_jobs SET status = :status, attempt = 1, claim_id = :claim,
                    lease_end = clock_timestamp() + interval '10 minutes',
                    outcome = jsonb_build_object('outcome', CAST(:status AS text),
                        'data', jsonb_build_object('code', CAST(:reason AS text)))
                WHERE id = :id
            """), {"status": status, "claim": uuid4(), "reason": reason, "id": job_id})
        return job_id


def _tool(client, token, arguments=SCOPE):
    return mcp(client, token, "tools/call", {"name": TOOL, "arguments": arguments})


def _proposals(client, assistant, owner):
    response = client.get(assistant + "/sync-retries", headers=owner)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store", response.text
    return {row["id"]: row for row in response.json()["records"]}


def _retries(tenant):
    with session_scope(tenant_id=tenant) as session:
        return session.execute(text("""
            SELECT * FROM connector_jobs WHERE request_key LIKE 'sync-retry:%' ORDER BY created_at
        """)).mappings().all()


def _preview(client, assistant, owner, channel=CHANNEL):
    response = client.post(assistant + "/sync-retries/preview", headers=owner, json={"channel": channel})
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store", response.text
    return response.json()


def _grant(client, assistant, owner, blocks=BLOCKS):
    response = client.post(assistant + "/mcp-grants", headers=owner, json=blocks)
    assert response.status_code == 201, response.text
    return response.json()


def _confirm(client, assistant, owner, proposal_id):
    return client.post(f"{assistant}/sync-retries/{proposal_id}/confirm", headers=owner)


def _wait_for_queue_lock(blocker):
    blocker_pid = blocker.scalar(text("SELECT pg_backend_pid()"))
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        waiting = blocker.scalar(text("""
            SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory'
              AND NOT granted AND :pid = ANY(pg_blocking_pids(pid)))
        """), {"pid": blocker_pid})
        if waiting:
            return
        time.sleep(0.02)
    pytest.fail("Confirmation must wait for the real queue advisory lock")


def test_sync_retry_requires_both_blocks_and_owner_and_serializes_confirmation(seller_stores):
    client, a, b, owner_a, owner_b, staff, _ = seller_stores
    assistant, foreign = _assistant(a), _assistant(b)
    preview_path = assistant + "/sync-retries/preview"
    assert client.post(preview_path, headers=owner_a, json=SCOPE).status_code == 403
    assert client.get(assistant + "/sync-retries", headers=owner_a).status_code == 403
    assert client.put(assistant, headers=owner_a, json={"blocks": ["sync_retry"]}).json()["enabled"] == []
    assert client.put(assistant, headers=owner_a, json={"blocks": ["sync"]}).json()["available"] == ["sync"]
    legacy = _grant(client, assistant, owner_a, {"blocks": ["sync"]})
    assert legacy["blocks"] == ["sync"]
    assert client.put(assistant, headers=owner_a, json=BLOCKS).json()["available"] == BLOCKS["blocks"]
    assert client.put(foreign, headers=owner_b, json=BLOCKS).status_code == 200
    assert client.post(assistant + "/mcp-grants", headers=owner_a, json={"blocks": ["sync_retry"]}).status_code == 403
    assert client.post(assistant + "/mcp-grants", headers=staff, json=BLOCKS).status_code == 403
    assert client.post(preview_path, headers=staff, json=SCOPE).status_code == 403
    assert client.get(assistant + "/sync-retries", headers=staff).status_code == 403
    assert client.post(preview_path, headers=owner_b, json=SCOPE).status_code == 403
    assert client.post(preview_path, headers=owner_a, json=SCOPE).status_code == 409
    assert client.post(preview_path, headers=owner_a, json={**SCOPE, "payload": PAYLOAD}).status_code == 422
    assert client.post(assistant + "/report/sync_retry", headers=owner_a, json={}).status_code == 422
    assert {row["name"] for row in mcp(client, legacy["token"], "tools/list")["tools"]} == {"get_sync_status"}
    assert _tool(client, legacy["token"])["isError"]

    failed = _job(a)
    _job(a, job_type="push_statuses")
    _job(a, status="pending", payload={"operation": "import"})
    _job(b)
    grant = _grant(client, assistant, owner_a)
    tools = {row["name"]: row for row in mcp(client, grant["token"], "tools/list")["tools"]}
    assert set(tools) == {"get_sync_status", TOOL}
    assert tools[TOOL]["annotations"]["readOnlyHint"] is False
    assert _tool(client, grant["token"], {**SCOPE, "since": PAYLOAD["since"]})["isError"]
    mcp_preview = _tool(client, grant["token"])["structuredContent"]
    cabinet = _preview(client, assistant, owner_a)
    other = _preview(client, foreign, owner_b)
    assert _retries(a) == _retries(b) == []
    assert cabinet["source"] == "cabinet" and mcp_preview["source"] == "mcp"
    assert cabinet["since"] == mcp_preview["since"] == "2026-03-10T00:00:00Z"
    assert cabinet["until"] == mcp_preview["until"] == "2026-03-11T00:00:00Z"
    assert set(cabinet) == {"id", "channel", "since", "until", "created_at", "expires_at", "source", "state", "confirmed_at"}
    assert datetime.fromisoformat(cabinet["expires_at"]) - datetime.fromisoformat(cabinet["created_at"]) == timedelta(minutes=10)
    assert cabinet["state"] == mcp_preview["state"] == "pending" and cabinet["confirmed_at"] is None
    assert "synthetic-binding-123" not in str(mcp_preview)
    assert _confirm(client, foreign, owner_b, cabinet["id"]).status_code == 404
    assert _confirm(client, assistant, staff, cabinet["id"]).status_code == 403
    assert _confirm(client, assistant, {"Authorization": f"Bearer {grant['token']}"}, cabinet["id"]).status_code == 401
    assert mcp(client, grant["token"], "tools/call", {"name": "confirm_sync_retry", "arguments": {"id": cabinet["id"]}})["isError"]
    assert client.post(f"{assistant}/sync-retries/{cabinet['id']}/confirm", headers=owner_a, json={}).status_code == 422

    start = Barrier(4)
    ids = [cabinet["id"], mcp_preview["id"]] * 2

    def race(proposal_id):
        start.wait(timeout=10)
        return proposal_id, _confirm(client, assistant, owner_a, proposal_id)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(race, ids))
    assert sorted(response.status_code for _, response in results) == [200, 200, 409, 409]
    accepted = {proposal_id for proposal_id, response in results if response.status_code == 200}
    accepted_id, = accepted
    record = _proposals(client, assistant, owner_a)[accepted_id]
    assert record["state"] == "queued" and record["confirmed_at"]
    assert _confirm(client, assistant, owner_a, accepted_id).json() == record
    states = _proposals(client, assistant, owner_a)
    assert sorted(row["state"] for row in states.values()) == ["queued", "stale"]
    retry, = _retries(a)
    assert (retry["request_key"], retry["job_type"], retry["status"], retry["attempt"], retry["max_attempts"]) == (
        f"sync-retry:{failed}", "pull_orders", "pending", 0, 3,
    )
    assert retry["payload"] == PAYLOAD
    assert _retries(b) == []
    assert _proposals(client, foreign, owner_b) == {other["id"]: other}
    with session_scope(tenant_id=b) as session:
        assert session.scalars(text("SELECT id FROM seller_sync_retries")).all() == [UUID(other["id"])]
    with session_scope(tenant_id=a) as session:
        audit = session.execute(text("""
            SELECT source_job_id, queued_job_id, created_by, decided_by, source, grant_id
            FROM seller_sync_retries WHERE id = :id
        """), {"id": UUID(accepted_id)}).mappings().one()
        assert audit["source_job_id"] == failed and audit["queued_job_id"] == retry["id"]
        assert audit["created_by"] == audit["decided_by"]
        assert audit["source"] == record["source"]
        if record["source"] == "mcp":
            assert str(audit["grant_id"]) == grant["id"]


@pytest.mark.parametrize("kept", [["sync"], ["sync_retry"]])
def test_sync_retry_revoke_and_disable_do_not_revive_proposals_or_change_existing_jobs(seller_stores, kept):
    client, a, _, owner, _, _, _ = seller_stores
    assistant = _assistant(a)
    client.put(assistant, headers=owner, json=BLOCKS).raise_for_status()
    _job(a)
    grant = _grant(client, assistant, owner)
    queued = _tool(client, grant["token"])["structuredContent"]
    assert _confirm(client, assistant, owner, queued["id"]).json()["state"] == "queued"
    job, = _retries(a)
    _job(a, channel="wildberries-sandbox")
    unconfirmed = _tool(client, grant["token"], {"channel": "wildberries-sandbox"})["structuredContent"]
    assert client.delete(f"{assistant}/mcp-grants/{grant['id']}", headers=owner).status_code == 204
    assert _proposals(client, assistant, owner)[unconfirmed["id"]]["state"] == "stale"
    assert _confirm(client, assistant, owner, unconfirmed["id"]).status_code == 403
    mcp(client, grant["token"], "tools/list", status=401)

    old = _preview(client, assistant, owner, "wildberries-sandbox")
    assert "sync_retry" not in client.put(assistant, headers=owner, json={"blocks": kept}).json()["available"]
    assert _confirm(client, assistant, owner, old["id"]).status_code == 403
    client.put(assistant, headers=owner, json=BLOCKS).raise_for_status()
    current = _proposals(client, assistant, owner)
    assert current[old["id"]]["state"] == "stale" and current[queued["id"]]["state"] == "queued"
    assert _confirm(client, assistant, owner, old["id"]).status_code == 409
    assert _retries(a) == [job]
    new = _preview(client, assistant, owner, "wildberries-sandbox")
    assert _confirm(client, assistant, owner, new["id"]).json()["state"] == "queued"
    assert len(_retries(a)) == 2


def test_sync_retry_compatible_with_0072_settings_and_mcp_writes(seller_stores):
    client, a, b, owner, other_owner, _, _ = seller_stores
    assistant = _assistant(a)
    for shop, headers in ((assistant, owner), (_assistant(b), other_owner)):
        client.put(shop, headers=headers, json=BLOCKS).raise_for_status()
    _job(a)
    active = _grant(client, assistant, owner)
    revoked = _grant(client, assistant, owner)
    queued = _preview(client, assistant, owner)
    assert _confirm(client, assistant, owner, queued["id"]).json()["state"] == "queued"
    _job(a, channel="wildberries-sandbox")
    scope = {"channel": "wildberries-sandbox"}
    cabinet = _preview(client, assistant, owner, **scope)
    delegated = _tool(client, revoked["token"], scope)["structuredContent"]

    # A same-value save from the current Core keeps pending proposals.
    client.put(assistant, headers=owner, json=BLOCKS).raise_for_status()
    assert _proposals(client, assistant, owner)[cabinet["id"]]["state"] == "pending"

    # Core 0072 selects and writes only blocks. In particular its PUT still means
    # a full policy replacement when the visible array has not changed.
    legacy_token = active["token"].rsplit(".", 1)[0] + "." + "a" * 43
    with session_scope(tenant_id=a) as session:
        assert session.scalar(text("SELECT blocks FROM seller_agent_access WHERE tenant_id=:tenant"), {"tenant": a}) == ["sync"]
        grant_rows = session.execute(text("SELECT blocks FROM seller_mcp_grants WHERE tenant_id=:tenant"),
                                     {"tenant": a}).scalars().all()
        assert grant_rows == [["sync"], ["sync"]]
        session.execute(text("""
            INSERT INTO seller_agent_access (tenant_id, blocks) VALUES (:tenant, ARRAY['sync'])
            ON CONFLICT (tenant_id) DO UPDATE SET blocks = excluded.blocks
        """), {"tenant": a})
        session.execute(text("""
            INSERT INTO seller_mcp_grants
                (tenant_id, id, subject_user_id, token_hash, blocks, expires_at)
            SELECT tenant_id, :id, subject_user_id, :hash, ARRAY['sync'], expires_at
            FROM seller_mcp_grants WHERE tenant_id = :tenant AND id = :source
        """), {"tenant": a, "id": uuid4(), "source": UUID(active["id"]), "hash": seller_agent.digest(legacy_token)})
        session.execute(text("""
            UPDATE seller_mcp_grants SET revoked_at = coalesce(revoked_at, clock_timestamp())
            WHERE tenant_id = :tenant AND id = :id
        """), {"tenant": a, "id": UUID(revoked["id"])})

    assert client.get(assistant, headers=owner).json()["enabled"] == ["sync"]
    assert client.get(_assistant(b), headers=other_owner).json()["enabled"] == BLOCKS["blocks"]
    assert {row["name"] for row in mcp(client, active["token"], "tools/list")["tools"]} == {"get_sync_status"}
    assert _confirm(client, assistant, owner, cabinet["id"]).status_code == 403
    client.put(assistant, headers=owner, json=BLOCKS).raise_for_status()
    assert {row["name"] for row in mcp(client, active["token"], "tools/list")["tools"]} == {"get_sync_status", TOOL}
    assert {row["name"] for row in mcp(client, legacy_token, "tools/list")["tools"]} == {"get_sync_status"}
    mcp(client, revoked["token"], "tools/list", status=401)
    records = _proposals(client, assistant, owner)
    assert records[cabinet["id"]]["state"] == records[delegated["id"]]["state"] == "stale"
    assert records[queued["id"]]["state"] == "queued"
    assert _confirm(client, assistant, owner, cabinet["id"]).status_code == 409
    assert _confirm(client, assistant, owner, delegated["id"]).status_code == 403
    assert len(_retries(a)) == 1
    assert _preview(client, assistant, owner, **scope)["state"] == "pending"


def test_sync_retry_detects_expiry_changed_binding_newer_sync_and_older_active_sync(seller_stores):
    client, a, _, owner, _, _, _ = seller_stores
    assistant = _assistant(a)
    client.put(assistant, headers=owner, json=BLOCKS).raise_for_status()
    older_active = _job(a, status="running")
    failure = _job(a)
    assert client.post(assistant + "/sync-retries/preview", headers=owner, json=SCOPE).status_code == 409
    with session_scope(tenant_id=a) as session:
        session.execute(text("UPDATE connector_jobs SET status = 'succeeded' WHERE id = :id"), {"id": older_active})
    expired = _preview(client, assistant, owner)
    with session_scope(tenant_id=a) as session:
        session.execute(text("""
            UPDATE seller_sync_retries SET created_at = created_at - interval '11 minutes',
                expires_at = expires_at - interval '11 minutes' WHERE id = :id
        """), {"id": UUID(expired["id"])})
    assert _proposals(client, assistant, owner)[expired["id"]]["state"] == "expired"
    assert _confirm(client, assistant, owner, expired["id"]).json()["error"]["code"] == "seller_sync_retry_expired"

    changed = _preview(client, assistant, owner)
    with session_scope(tenant_id=a) as session:
        session.execute(text("""
            UPDATE connector_jobs SET payload = jsonb_set(payload, '{seller_id}', '"another-binding"')
            WHERE id = :id
        """), {"id": failure})
    assert _proposals(client, assistant, owner)[changed["id"]]["state"] == "stale"
    assert _confirm(client, assistant, owner, changed["id"]).status_code == 409
    before_newer = _preview(client, assistant, owner)
    _job(a, status="succeeded")
    assert _proposals(client, assistant, owner)[before_newer["id"]]["state"] == "stale"
    assert _confirm(client, assistant, owner, before_newer["id"]).status_code == 409
    assert client.post(assistant + "/sync-retries/preview", headers=owner, json=SCOPE).status_code == 409
    assert _retries(a) == []


def test_sync_retry_copies_only_valid_marketplace_poll_payload_and_limits_history(seller_stores):
    client, a, _, owner, _, _, _ = seller_stores
    assistant = _assistant(a)
    client.put(assistant, headers=owner, json=BLOCKS).raise_for_status()
    invalid_cases = (
        (CHANNEL, {**PAYLOAD, "operation": "import"}, "provider_or_core_unavailable"),
        (CHANNEL, {**PAYLOAD, "access_key": "do-not-copy"}, "provider_or_core_unavailable"),
        (CHANNEL, {**PAYLOAD, "since": "2026-03-10T00:00:00"}, "provider_or_core_unavailable"),
        (CHANNEL, {**PAYLOAD, "since": PAYLOAD["until"]}, "provider_or_core_unavailable"),
        (CHANNEL, PAYLOAD, "seller_binding_mismatch"),
        ("wildberries-sandbox", {**PAYLOAD, "since": "2025-03-10T00:00:00Z"}, "provider_or_core_unavailable"),
        ("yandex-market-test", PAYLOAD, "provider_or_core_unavailable"),
    )
    for channel, payload, reason in invalid_cases:
        _job(a, channel=channel, payload=payload, reason=reason)
        assert client.post(assistant + "/sync-retries/preview", headers=owner, json={"channel": channel}).status_code == 409
    market = {key: value for key, value in PAYLOAD.items() if key != "seller_id"}
    market.update(business_id=321, campaign_id=123)
    _job(a, channel="yandex-market-test", payload=market)
    ids = [_preview(client, assistant, owner, "yandex-market-test")["id"] for _ in range(21)]
    assert list(_proposals(client, assistant, owner)) == list(reversed(ids[1:]))
    assert _confirm(client, assistant, owner, ids[-1]).json()["state"] == "queued"
    retry, = _retries(a)
    assert retry["payload"] == market


def test_sync_retry_rechecks_grant_expiration_after_waiting_for_queue_lock(seller_stores):
    client, a, _, owner, _, _, _ = seller_stores
    assistant = _assistant(a)
    client.put(assistant, headers=owner, json=BLOCKS).raise_for_status()
    _job(a)
    grant = _grant(client, assistant, owner)
    proposal = _tool(client, grant["token"])["structuredContent"]
    with session_scope(tenant_id=a) as session:
        expires = session.scalar(text("""
            UPDATE seller_mcp_grants SET expires_at = clock_timestamp() + interval '4 seconds'
            WHERE id = :id RETURNING expires_at
        """), {"id": UUID(grant["id"])})
    with ThreadPoolExecutor(max_workers=1) as pool:
        with session_scope(tenant_id=a) as blocker:
            ConnectorJobsRepository(blocker, a, CHANNEL).lock_status_sync()
            pending = pool.submit(_confirm, client, assistant, owner, proposal["id"])
            _wait_for_queue_lock(blocker)
            blocker.execute(text("SELECT pg_sleep(GREATEST(0, EXTRACT(epoch FROM (:expiry - clock_timestamp()))) + 0.02)"),
                            {"expiry": expires})
        response = pending.result(timeout=10)
        assert response.status_code == 403, response.text
    assert _proposals(client, assistant, owner)[proposal["id"]]["state"] == "stale"
    assert _retries(a) == []


def test_normal_queue_submission_invalidates_waiting_retry_without_deadlock(seller_stores):
    client, a, _, owner, _, _, _ = seller_stores
    assistant = _assistant(a)
    client.put(assistant, headers=owner, json=BLOCKS).raise_for_status()
    _job(a)
    proposal = _preview(client, assistant, owner)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with session_scope(tenant_id=a) as operator:
            queue = ConnectorJobsRepository(operator, a, CHANNEL)
            queue.lock_status_sync()
            pending = pool.submit(_confirm, client, assistant, owner, proposal["id"])
            _wait_for_queue_lock(operator)
            job, created = queue.enqueue("regular-newer-sync", "pull_orders", PAYLOAD, 3)
            assert created and job["status"] == "pending"
        assert pending.result(timeout=10).status_code == 409
    assert _proposals(client, assistant, owner)[proposal["id"]]["state"] == "stale"
    assert _retries(a) == []


def test_sync_retry_rechecks_the_proposer_role(seller_stores):
    client, a, _, owner, _, staff, _ = seller_stores
    assistant = _assistant(a)
    client.put(assistant, headers=owner, json=BLOCKS).raise_for_status()
    _job(a)
    grant = _grant(client, assistant, owner)
    proposal = _tool(client, grant["token"])["structuredContent"]
    with session_scope(tenant_id=a) as session:
        former = session.scalar(text("""
            UPDATE seller_memberships SET role = 'staff' WHERE tenant_id = :tenant AND role = 'owner' RETURNING user_id
        """), {"tenant": a})
        session.execute(text("""
            UPDATE seller_memberships SET role = 'owner' WHERE tenant_id = :tenant AND user_id <> :former
        """), {"tenant": a, "former": former})
    assert _proposals(client, assistant, staff)[proposal["id"]]["state"] == "stale"
    assert _confirm(client, assistant, staff, proposal["id"]).status_code == 403
    assert _confirm(client, assistant, owner, proposal["id"]).status_code == 403
    assert _retries(a) == []
    current = _preview(client, assistant, staff)
    assert _confirm(client, assistant, staff, current["id"]).json()["state"] == "queued"

    with session_scope(tenant_id=a) as session:
        session.execute(text("UPDATE seller_memberships SET role = 'staff' WHERE tenant_id = :tenant AND role = 'owner'"),
                        {"tenant": a})
        session.execute(text("UPDATE seller_memberships SET role = 'owner' WHERE tenant_id = :tenant AND user_id = :former"),
                        {"tenant": a, "former": former})
    assert _proposals(client, assistant, owner)[proposal["id"]]["state"] == "stale"
    assert _confirm(client, assistant, owner, proposal["id"]).status_code == 403
    assert {row["name"] for row in mcp(client, grant["token"], "tools/list")["tools"]} == {"get_sync_status"}


def test_sync_retry_rolls_back_enqueue_when_confirmation_row_cannot_be_updated(seller_stores):
    client, a, _, owner, _, _, _ = seller_stores
    assistant = _assistant(a)
    client.put(assistant, headers=owner, json=BLOCKS).raise_for_status()
    _job(a)
    proposal = _preview(client, assistant, owner)
    with db._engine.begin() as conn:
        conn.execute(text("""
            ALTER TABLE seller_sync_retries ADD CONSTRAINT fixture_fail_sync_retry
            CHECK (id <> :id OR queued_job_id IS NULL) NOT VALID
        """), {"id": UUID(proposal["id"])})
    try:
        with pytest.raises(IntegrityError, match="fixture_fail_sync_retry"):
            _confirm(client, assistant, owner, proposal["id"])
        assert _retries(a) == []
        assert _proposals(client, assistant, owner)[proposal["id"]]["state"] == "pending"
    finally:
        with db._engine.begin() as conn:
            conn.execute(text("ALTER TABLE seller_sync_retries DROP CONSTRAINT fixture_fail_sync_retry"))
    assert _confirm(client, assistant, owner, proposal["id"]).json()["state"] == "queued"
