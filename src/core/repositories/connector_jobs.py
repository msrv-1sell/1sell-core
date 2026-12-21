"""PostgreSQL storage for a connector's job queue."""

from typing import Literal, get_args
from uuid import uuid4

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB

SCOPE = "tenant_id = :tenant AND channel = :channel"
EXPIRED = "status = 'running' AND lease_end <= clock_timestamp()"
# An expired hosted write may already have reached the marketplace.
NO_LEASE_RECLAIM = "channel LIKE 'saas-v1-%' AND job_type = 'push_statuses'"
SYNC_STATUS_JOB = "job_type = 'pull_orders' AND payload->>'operation' = 'sync_statuses'"
MarketplaceChannel = Literal[
    "ozon", "ozon-sandbox", "wildberries", "wildberries-sandbox", "yandex-market", "yandex-market-test",
]
MARKETPLACE_CHANNELS = get_args(MarketplaceChannel)


class ConnectorJobsRepository:
    def __init__(self, session, tenant: str, channel: str):
        self.session = session
        self.scope = {"tenant": tenant, "channel": channel}

    @staticmethod
    def marketplace_status(session, tenant, *, imports_only=False, channel=None):
        return session.execute(text("""
            WITH scoped AS (
                SELECT id, channel, created_at, status, not_before, attempt, max_attempts, lease_end,
                       outcome->'data' AS data,
                       status = 'running' AND lease_end <= statement_timestamp() AS lease_expired,
                       CASE
                           WHEN job_type = 'push_statuses' THEN 'push_statuses'
                           WHEN job_type = 'pull_orders'
                               AND coalesce(payload->>'operation', 'import') = 'import' THEN 'import'
                           WHEN job_type = 'pull_orders'
                               AND payload->>'operation' = 'sync_statuses' THEN 'sync_statuses'
                       END AS operation
                FROM connector_jobs
                WHERE tenant_id = :tenant AND channel IN :channels
                    AND (CAST(:channel AS text) IS NULL OR channel = :channel)
                    AND job_type IN ('pull_orders', 'push_statuses')
            ), states AS (
                SELECT *, CASE
                    WHEN lease_expired AND attempt = max_attempts THEN 'failed'
                    WHEN lease_expired OR (status = 'pending' AND attempt > 0) THEN 'retry_scheduled'
                    ELSE status
                END AS current_state
                FROM scoped
                WHERE operation IS NOT NULL AND (NOT :imports_only OR operation = 'import')
            ), latest AS (
                SELECT DISTINCT ON (channel, operation) *,
                    count(*) FILTER (WHERE current_state = 'pending') OVER shop_operation AS queued,
                    count(*) FILTER (WHERE current_state = 'running') OVER shop_operation AS running,
                    count(*) FILTER (WHERE current_state = 'retry_scheduled') OVER shop_operation AS retrying
                FROM states
                WINDOW shop_operation AS (PARTITION BY channel, operation)
                ORDER BY channel, operation, created_at DESC, id DESC
            ), successful AS (
                SELECT DISTINCT ON (channel, operation) channel, operation, not_before, data
                FROM states WHERE status = 'succeeded'
                ORDER BY channel, operation, not_before DESC, id DESC
            )
            SELECT l.channel, l.operation, l.created_at, l.not_before, l.lease_end,
                   l.attempt, l.max_attempts, l.queued, l.running, l.retrying, l.current_state AS status,
                   CASE WHEN l.lease_expired THEN 'lease_expired' ELSE l.data->>'code' END AS reason,
                   l.data->'status' AS error_http_status,
                   CASE WHEN l.status = 'succeeded' THEN l.data->'orders' END AS orders,
                   s.not_before AS last_success_at,
                   s.data->'orders' AS last_success_orders,
                   s.data->'present_after_conflict' AS present_after_conflict,
                   s.data->'updated' AS updated, s.data->'unchanged' AS unchanged,
                   s.data->'stale' AS stale, s.data->'missing' AS missing
            FROM latest l LEFT JOIN successful s USING (channel, operation)
            ORDER BY l.channel, l.operation
        """).bindparams(bindparam("channels", expanding=True)), {
            "tenant": tenant, "channels": MARKETPLACE_CHANNELS, "imports_only": imports_only, "channel": channel,
        }).mappings().all()

    def enqueue(self, request_key, job_type, payload, max_attempts):
        if job_type == "pull_orders" and payload.get("operation") == "sync_statuses":
            self.lock_status_sync()
        row = self.session.execute(text("""
            INSERT INTO connector_jobs (id, tenant_id, channel, request_key, job_type, payload, max_attempts)
            VALUES (:id, :tenant, :channel, :key, :type, :payload, :maximum)
            ON CONFLICT (tenant_id, channel, request_key) DO NOTHING
            RETURNING *
        """).bindparams(bindparam("payload", type_=JSONB)), {
            **self.scope, "id": uuid4(), "key": request_key, "type": job_type, "payload": payload,
            "maximum": max_attempts,
        }).mappings().one_or_none()
        if row is not None:
            return row, True
        previous = self.session.execute(text(f"""
            SELECT * FROM connector_jobs WHERE {SCOPE} AND request_key = :key
        """), {**self.scope, "key": request_key}).mappings().one()
        return previous, False

    def lock_status_sync(self):
        # All Core submissions of a status sync serialize with the retry eligibility check.
        self.session.execute(text("""
            SELECT pg_advisory_xact_lock(hashtextextended(
                json_build_array('connector_status_sync', CAST(:tenant AS text), CAST(:channel AS text))::text, 0
            ))
        """), self.scope)

    def latest_failed_status_sync(self):
        return self.session.execute(text(f"""
            SELECT latest.id, latest.payload, latest.max_attempts, latest.outcome
            FROM (
                SELECT id, status, payload, max_attempts, outcome
                FROM connector_jobs WHERE {SCOPE} AND {SYNC_STATUS_JOB}
                ORDER BY created_at DESC, id DESC LIMIT 1
            ) latest
            WHERE latest.status = 'failed' AND NOT EXISTS (
                SELECT 1 FROM connector_jobs
                WHERE {SCOPE} AND {SYNC_STATUS_JOB} AND (
                    status = 'pending' OR (status = 'running' AND (
                        attempt < max_attempts OR lease_end > statement_timestamp()
                    ))
                )
            )
        """), self.scope).mappings().one_or_none()

    def pending(self, job_type, limit):
        type_filter = "AND job_type = :type" if job_type is not None else ""
        return self.session.execute(text(f"""
            SELECT * FROM connector_jobs
            WHERE {SCOPE} AND attempt < max_attempts AND ((status = 'pending' AND not_before <= clock_timestamp())
                OR ({EXPIRED} AND NOT ({NO_LEASE_RECLAIM}))) {type_filter}
            ORDER BY CASE WHEN status = 'running' THEN lease_end ELSE not_before END, id
            LIMIT :limit
        """), {**self.scope, "type": job_type, "limit": limit}).mappings().all()

    def lock_job(self, job_id):
        return self.session.execute(text(f"""
            SELECT * FROM connector_jobs WHERE {SCOPE} AND id = :id FOR UPDATE
        """), {**self.scope, "id": job_id}).mappings().one_or_none()

    def clock(self):
        return self.session.scalar(text("SELECT clock_timestamp()"))

    def claim(self, job_id, claim_id, lease_end):
        return self.session.execute(text(f"""
            UPDATE connector_jobs SET status = 'running', claim_id = :claim, lease_end = :end,
                attempt = attempt + 1, outcome = NULL
            WHERE {SCOPE} AND id = :id AND (status = 'pending' OR (status = 'running' AND NOT ({NO_LEASE_RECLAIM})))
            RETURNING *
        """), {**self.scope, "id": job_id, "claim": claim_id, "end": lease_end}).mappings().one_or_none()

    def finish(self, job_id, status, outcome, not_before):
        return self.session.execute(text(f"""
            UPDATE connector_jobs SET status = :status, outcome = :outcome, not_before = :due
            WHERE {SCOPE} AND id = :id RETURNING *
        """).bindparams(bindparam("outcome", type_=JSONB)), {
            **self.scope, "id": job_id, "status": status, "outcome": outcome, "due": not_before,
        }).mappings().one()

    def dead_letters(self, limit, offset):
        # A terminal expiry is visible even without a background worker.
        return self.session.execute(text(f"""
            SELECT id, job_type, attempt, max_attempts, created_at,
                CASE WHEN status = 'running' THEN lease_end ELSE not_before END AS failed_at,
                CASE WHEN status = 'running' THEN 'lease_expired' ELSE 'worker_reported' END AS reason
            FROM connector_jobs WHERE {SCOPE} AND (
                status = 'failed' OR ({EXPIRED} AND (attempt = max_attempts OR ({NO_LEASE_RECLAIM})))
            )
            ORDER BY failed_at DESC, id LIMIT :limit OFFSET :offset
        """), {**self.scope, "limit": limit, "offset": offset}).mappings().all()
