"""Prepare and confirm retries of the last failed marketplace status reconciliation."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from ..db import session_scope
from .saas_legal import require_store_policy
from ..repositories.connector_jobs import ConnectorJobsRepository, MarketplaceChannel
from . import seller_agent as agent
from . import seller_memberships as sellers

RetryState = Literal["pending", "expired", "stale", "queued"]
PROPOSAL_TTL = timedelta(minutes=10)
SELLER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


class RetryPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: MarketplaceChannel


class RetryProposal(BaseModel):
    id: UUID
    channel: MarketplaceChannel
    since: datetime = Field(validation_alias="window_since")
    until: datetime = Field(validation_alias="window_until")
    created_at: datetime
    expires_at: datetime
    source: Literal["cabinet", "mcp"]
    state: RetryState
    confirmed_at: datetime | None


class RetryJournal(BaseModel):
    records: list[RetryProposal]


@dataclass(frozen=True)
class RetrySource:
    id: UUID
    payload: dict[str, str | int]
    since: datetime
    until: datetime
    max_attempts: int

    def digest(self) -> str:
        return sha256(json.dumps([self.payload, self.max_attempts], sort_keys=True).encode()).hexdigest()


def _failure_source(queue: ConnectorJobsRepository, channel: MarketplaceChannel) -> RetrySource | None:
    job = queue.latest_failed_status_sync()
    if job is None:
        return None

    outcome = job["outcome"]
    detail = outcome.get("data") if isinstance(outcome, dict) else None
    if isinstance(detail, dict) and detail.get("code") == "seller_binding_mismatch":
        return None

    payload = job["payload"]
    scope_keys = {"business_id", "campaign_id"} if channel.startswith("yandex-market") else {"seller_id"}
    if not isinstance(payload, dict) or set(payload) != scope_keys | {"operation", "since", "until"}:
        return None
    if "seller_id" in scope_keys:
        if not isinstance(payload["seller_id"], str) or not SELLER_ID.fullmatch(payload["seller_id"]):
            return None
    elif any(type(payload[key]) is not int or payload[key] <= 0 for key in scope_keys):
        return None

    try:
        since = datetime.fromisoformat(payload["since"])
        until = datetime.fromisoformat(payload["until"])
        if since.utcoffset() is None or until.utcoffset() is None:
            return None
        since, until = since.astimezone(timezone.utc), until.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None
    if since >= until or (channel.startswith("wildberries") and until - since > timedelta(days=30)):
        return None
    return RetrySource(job["id"], payload, since, until, job["max_attempts"])


def _source_matches(row, source: RetrySource | None) -> bool:
    return source is not None and row["source_job_id"] == source.id and row["source_digest"] == source.digest()


def _grant_allows_retry(grant) -> bool:
    return grant is not None and set(agent.SYNC_RETRY_BLOCKS).issubset(grant["blocks"])


def _check_grant_expiry(expires_at: datetime | None, now: datetime) -> None:
    if expires_at is not None and now >= expires_at:
        raise sellers.seller_error(403, "seller_sync_retry_grant_forbidden")


def invalidate_pending(session, tenant_id: str, user_id: int, *, grant_id: UUID | None = None) -> None:
    session.execute(text("""
        UPDATE seller_sync_retries SET
            state = CASE WHEN expires_at <= statement_timestamp() THEN 'expired' ELSE 'stale' END,
            decided_at = statement_timestamp(), decided_by = :actor
        WHERE tenant_id = :tenant AND state = 'pending'
          AND (CAST(:grant AS uuid) IS NULL OR grant_id = :grant)
    """), {"tenant": tenant_id, "actor": user_id, "grant": grant_id})


def _proposal(row, *, state: RetryState | None = None) -> RetryProposal:
    state = state or row["state"]
    return RetryProposal.model_validate({
        **row, "state": state, "confirmed_at": row["decided_at"] if state == "queued" else None,
    })


def _preview_actor(session, tenant_id: str, user_id: int | None, token_hash: str | None, *, lock: bool):
    grant = None
    if token_hash is not None:
        grant = agent.lookup_grant(session, tenant_id, token_hash, lock=lock)
        if not _grant_allows_retry(grant):
            raise sellers.seller_error(403, "seller_agent_block_forbidden")
        user_id = grant["subject_user_id"]
    actor = agent.authorize_blocks(session, tenant_id, *agent.SYNC_RETRY_BLOCKS, user_id=user_id, lock=lock)
    return actor, grant


def preview(tenant_id: str, inputs: RetryPreview, *, user_id: int | None = None,
            token_hash: str | None = None) -> RetryProposal:
    with session_scope(tenant_id=tenant_id) as session:
        _preview_actor(session, tenant_id, user_id, token_hash, lock=False)
        queue = ConnectorJobsRepository(session, tenant_id, inputs.channel)
        queue.lock_status_sync()
        sellers.lock_active_shop(session, tenant_id)
        actor, grant = _preview_actor(session, tenant_id, user_id, token_hash, lock=True)
        require_store_policy(tenant_id)
        source = _failure_source(queue, inputs.channel)
        now = queue.clock()
        if grant is not None:
            _check_grant_expiry(grant["expires_at"], now)
        if source is None:
            raise sellers.seller_error(409, "seller_sync_retry_unavailable")
        row = session.execute(text("""
            INSERT INTO seller_sync_retries (
                tenant_id, id, channel, source_job_id, source_digest, window_since, window_until,
                created_at, expires_at, source, created_by, grant_id
            ) VALUES (
                :tenant, :id, :channel, :job, :digest, :since, :until, :now, :expires, :source, :actor, :grant
            )
            RETURNING *
        """), {
            "tenant": tenant_id, "id": uuid4(), "channel": inputs.channel, "job": source.id,
            "digest": source.digest(), "since": source.since, "until": source.until,
            "now": now, "expires": now + PROPOSAL_TTL, "source": "mcp" if grant else "cabinet",
            "actor": actor, "grant": grant["id"] if grant else None,
        }).mappings().one()
        return _proposal(row)


def journal(tenant_id: str, user_id: int) -> RetryJournal:
    with session_scope(tenant_id=tenant_id) as session:
        agent.authorize_blocks(session, tenant_id, *agent.SYNC_RETRY_BLOCKS, user_id=user_id)
        rows = session.execute(text("""
            SELECT * FROM seller_sync_retries WHERE tenant_id = :tenant
            ORDER BY created_at DESC, id DESC LIMIT 20
        """), {"tenant": tenant_id}).mappings().all()
        now = session.scalar(text("SELECT clock_timestamp()"))
        eligible = {}
        grants = {}
        records = []
        for row in rows:
            state = row["state"]
            if state == "pending":
                channel = row["channel"]
                if now >= row["expires_at"]:
                    state = "expired"
                elif row["created_by"] != user_id:
                    state = "stale"
                else:
                    grant_id = row["grant_id"]
                    if grant_id is not None:
                        if grant_id not in grants:
                            grants[grant_id] = agent.lookup_grant(session, tenant_id, grant_id=grant_id)
                        grant = grants[grant_id]
                        if not _grant_allows_retry(grant) or grant["subject_user_id"] != row["created_by"]:
                            records.append(_proposal(row, state="stale"))
                            continue
                    if channel not in eligible:
                        eligible[channel] = _failure_source(ConnectorJobsRepository(session, tenant_id, channel), channel)
                    if not _source_matches(row, eligible[channel]):
                        state = "stale"
            records.append(_proposal(row, state=state))
        return RetryJournal(records=records)


def _confirmation_source(session, tenant_id: str, row, user_id: int) -> datetime | None:
    grant_expiry = None
    if row["source"] == "mcp":
        grant = agent.lookup_grant(session, tenant_id, grant_id=row["grant_id"], lock=True)
        if not _grant_allows_retry(grant) or grant["subject_user_id"] != row["created_by"]:
            raise sellers.seller_error(403, "seller_sync_retry_grant_forbidden")
        grant_expiry = grant["expires_at"]
    if row["created_by"] != user_id:
        agent.authorize_blocks(session, tenant_id, *agent.SYNC_RETRY_BLOCKS, user_id=row["created_by"])
    return grant_expiry


def _confirm_pending(
    session, queue: ConnectorJobsRepository, tenant_id: str, user_id: int, row, grant_expiry: datetime | None,
) -> RetryProposal:
    channel = row["channel"]
    source = _failure_source(queue, channel)
    now = queue.clock()
    _check_grant_expiry(grant_expiry, now)
    state: RetryState = "expired" if now >= row["expires_at"] else "stale"
    queued_job_id = None
    if state == "stale" and source is not None and _source_matches(row, source):
        job, created = queue.enqueue(f"sync-retry:{source.id}", "pull_orders", source.payload, source.max_attempts)
        if created:
            if grant_expiry is not None:
                _check_grant_expiry(grant_expiry, queue.clock())
            state, queued_job_id = "queued", job["id"]
    result = session.execute(text("""
        UPDATE seller_sync_retries
        SET state = :state, decided_by = :actor, decided_at = :now, queued_job_id = :job
        WHERE tenant_id = :tenant AND id = :id
        RETURNING *
    """), {"tenant": tenant_id, "id": row["id"], "state": state, "actor": user_id,
           "now": now, "job": queued_job_id}).mappings().one()
    return _proposal(result)


def confirm(tenant_id: str, user_id: int, proposal_id: UUID) -> RetryProposal:
    with session_scope(tenant_id=tenant_id) as session:
        agent.authorize_blocks(session, tenant_id, *agent.SYNC_RETRY_BLOCKS, user_id=user_id, lock=False)
        params = {"tenant": tenant_id, "id": proposal_id}
        channel = session.scalar(text("""
            SELECT channel FROM seller_sync_retries WHERE tenant_id = :tenant AND id = :id
        """), params)
        if channel is None:
            raise sellers.seller_error(404, "seller_sync_retry_not_found")
        queue = ConnectorJobsRepository(session, tenant_id, channel)
        # Queue inserts can take a foreign key lock on the shop, so take the queue lock first.
        queue.lock_status_sync()
        sellers.lock_active_shop(session, tenant_id)
        agent.authorize_blocks(session, tenant_id, *agent.SYNC_RETRY_BLOCKS, user_id=user_id)
        row = session.execute(text("""
            SELECT * FROM seller_sync_retries WHERE tenant_id = :tenant AND id = :id FOR UPDATE
        """), params).mappings().one_or_none()
        if row is None or row["channel"] != channel:
            raise sellers.seller_error(404, "seller_sync_retry_not_found")
        grant_expiry = _confirmation_source(session, tenant_id, row, user_id)
        if row["state"] == "pending":
            require_store_policy(tenant_id)
            proposal = _confirm_pending(session, queue, tenant_id, user_id, row, grant_expiry)
        else:
            if grant_expiry is not None:
                _check_grant_expiry(grant_expiry, session.scalar(text("SELECT clock_timestamp()")))
            proposal = _proposal(row)
    if proposal.state == "expired":
        raise sellers.seller_error(409, "seller_sync_retry_expired")
    if proposal.state == "stale":
        raise sellers.seller_error(409, "seller_sync_retry_stale")
    return proposal
