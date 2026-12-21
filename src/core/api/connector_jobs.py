"""Operator job submission and scoped connector worker leases."""

import json
import os
from datetime import datetime, timedelta
from random import uniform
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from prometheus_client import Counter, Histogram
from pydantic import AfterValidator, AliasChoices, BaseModel, ConfigDict, Field, JsonValue, StringConstraints

from ..admin import _operator_secret
from ..db import session_scope
from ..services.saas_extension_enrollment import RuntimeGrant, runtime_allowed, runtime_grant
from ..services.saas_legal import require_store_policy, store_access_error
from ..mw.auth import JOBS_PREFIX
from ..mw.tenant import integration_access_mode
from ..repositories.api_keys import ApiKeysRepository, CONNECTOR_CHANNEL, connector_channel
from ..repositories.connector_jobs import ConnectorJobsRepository
from ..repositories.tenants import TenantsRepository
from .health import _registry


router = APIRouter(prefix=JOBS_PREFIX, tags=["connector jobs"], include_in_schema=os.getenv("DOCS_INTERNAL") == "1")
bearer = HTTPBearer(scheme_name="ConnectorJobKey", auto_error=False)
events = Counter("connector_jobs_transitions_total", "Committed connector job transitions", ["state"], registry=_registry)
wait_seconds = Histogram("connector_jobs_wait_seconds", "Seconds a connector job waited before claim", registry=_registry)

TenantId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
Channel = Annotated[str, StringConstraints(pattern=f"^{CONNECTOR_CHANNEL}$")]
JobType = Literal["pull_orders", "push_statuses", "publish_catalog"]


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def contains_null_character(value):
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, list):
        return any(contains_null_character(item) for item in value)
    if isinstance(value, dict):
        return any("\x00" in key or contains_null_character(item) for key, item in value.items())
    return False


def bound_data(value):
    if len(canonical(value)) > 32_768:
        raise ValueError("Job JSON exceeds 32 KiB")
    if contains_null_character(value):
        raise ValueError("Job JSON cannot contain null characters")
    return value


JobData = Annotated[dict[str, JsonValue], AfterValidator(bound_data)]


class WorkerInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class JobSubmission(WorkerInput):
    tenant_id: TenantId
    channel: Channel
    request_key: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")]
    type: JobType
    payload: JobData
    max_attempts: int = Field(default=5, ge=1, le=10, strict=True)


class Job(BaseModel):
    id: UUID
    type: JobType = Field(validation_alias=AliasChoices("job_type", "type"))
    payload: JobData
    attempt: int
    max_attempts: int
    not_before: datetime


class JobClaim(WorkerInput):
    claim_id: UUID
    expected_attempt: int = Field(ge=0, le=9, strict=True)
    lease_seconds: int = Field(default=300, ge=10, le=1800, strict=True)


class LeasedJob(Job):
    claim_id: UUID
    lease_end: datetime


class JobOutcome(WorkerInput):
    claim_id: UUID
    attempt: int = Field(ge=1, le=10, strict=True)
    outcome: Literal["succeeded", "retry", "failed"]
    data: JobData = Field(default_factory=dict)


class JobResult(BaseModel):
    id: UUID
    attempt: int
    status: Literal["succeeded", "retry_scheduled", "failed"]
    not_before: datetime


class DeadLetter(BaseModel):
    id: UUID
    type: JobType = Field(validation_alias=AliasChoices("job_type", "type"))
    attempt: int
    max_attempts: int
    created_at: datetime
    failed_at: datetime
    reason: Literal["worker_reported", "lease_expired"]


def require_connector(credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)]):
    if credentials is None:
        raise HTTPException(401, detail={"code": "connector_key_required"})
    with session_scope(tenant_id="") as session:
        binding = ApiKeysRepository.active_binding(session, credentials.credentials)
    if binding is None:
        raise HTTPException(401, detail={"code": "invalid_connector_key"})
    tenant, role = binding
    channel = connector_channel(role)
    if channel is None:
        raise HTTPException(403, detail={"code": "connector_role_required"})
    return tenant, channel


Connector = Annotated[tuple[str, str], Depends(require_connector)]
_HOSTED_CHANNELS = {
    "saas-v1-ozon": ("ozon", "connector.ozon"),
    "saas-v1-ozon-sandbox": ("ozon-sandbox", "connector.ozon"),
    "saas-v1-wildberries": ("wildberries", "connector.wildberries"),
    "saas-v1-wildberries-sandbox": ("wildberries-sandbox", "connector.wildberries"),
    "saas-v1-yandex-market": ("yandex-market", "connector.yandex-market"),
    "saas-v1-yandex-market-test": ("yandex-market-test", "connector.yandex-market"),
}


def _hosted_worker_grant(tenant: str, channel: str) -> RuntimeGrant | None:
    hosted = _HOSTED_CHANNELS.get(channel)
    return runtime_grant(tenant, hosted[1]) if hosted is not None and integration_access_mode() == "saas" else None


def _require_hosted_grant(session, tenant: str, channel: str, grant: RuntimeGrant | None) -> None:
    hosted = _HOSTED_CHANNELS.get(channel)
    if hosted is not None and not runtime_allowed(session, tenant, hosted[1], grant):
        raise HTTPException(403, detail={"code": "extension_runtime_unavailable"})


worker_router = APIRouter(prefix="/internal/v1/extensions/worker", include_in_schema=False)


@worker_router.post("/check", status_code=204)
def check_hosted_worker(response: Response, connector: Connector):
    tenant, channel = connector
    response.headers["Cache-Control"] = "private, no-store"
    if channel not in _HOSTED_CHANNELS:
        raise HTTPException(403, detail={"code": "extension_runtime_unavailable"})
    grant = _hosted_worker_grant(tenant, channel)
    with session_scope(tenant_id=tenant) as session:
        _require_hosted_grant(session, tenant, channel, grant)


@router.post("", response_model=Job, status_code=201, dependencies=[Depends(_operator_secret)])
def enqueue_job(job: JobSubmission, response: Response):
    response.headers["Cache-Control"] = "no-store"
    grant = _hosted_worker_grant(job.tenant_id, job.channel)
    with session_scope(tenant_id=job.tenant_id) as session:
        if not TenantsRepository(session).is_enabled(job.tenant_id):
            raise HTTPException(404, detail={"code": "active_tenant_required"})
        require_store_policy(job.tenant_id)
        _require_hosted_grant(session, job.tenant_id, job.channel, grant)
        queue = ConnectorJobsRepository(session, job.tenant_id, job.channel)
        row, created = queue.enqueue(job.request_key, job.type, job.payload, job.max_attempts)
        if (row["job_type"] != job.type or row["max_attempts"] != job.max_attempts
                or canonical(row["payload"]) != canonical(job.payload)):
            raise HTTPException(409, detail={"code": "job_submission_conflict"})
        result = Job.model_validate(row)
    if created:
        events.labels("queued").inc()
    else:
        response.status_code = 200
    return result


@router.get("", response_model=list[Job])
def pending_jobs(response: Response, connector: Connector, type: JobType | None = None,
                 limit: Annotated[int, Query(ge=1, le=100)] = 20, status: Literal["pending"] = "pending"):
    tenant, channel = connector
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Tenant-Id"] = tenant
    response.headers["X-Connector-Channel"] = _HOSTED_CHANNELS.get(channel, (channel,))[0]
    grant = _hosted_worker_grant(tenant, channel)
    with session_scope(tenant_id=tenant) as session:
        _require_hosted_grant(session, tenant, channel, grant)
        queue = ConnectorJobsRepository(session, tenant, channel)
        if store_access_error(tenant):
            if type is not None and type != "push_statuses":
                return []
            type = "push_statuses"
        return [Job.model_validate(row) for row in queue.pending(type, limit)]


@router.post("/{job_id}/ack", response_model=LeasedJob)
def claim_job(job_id: UUID, claim: JobClaim, response: Response, connector: Connector):
    response.headers["Cache-Control"] = "no-store"
    tenant, channel = connector
    grant = _hosted_worker_grant(tenant, channel)
    with session_scope(tenant_id=tenant) as session:
        _require_hosted_grant(session, tenant, channel, grant)
        queue = ConnectorJobsRepository(session, tenant, channel)
        row = queue.lock_job(job_id)
        if row is None:
            raise HTTPException(404, detail={"code": "job_not_found"})
        now = queue.clock()
        is_running = row["status"] == "running"
        if row["claim_id"] == claim.claim_id:
            if is_running and row["attempt"] == claim.expected_attempt + 1 and now < row["lease_end"]:
                return LeasedJob.model_validate(row)
            raise HTTPException(409, detail={"code": "job_claim_expired"})
        if row["job_type"] != "push_statuses":
            require_store_policy(tenant)
        due = row["lease_end"] if is_running else row["not_before"]
        if (row["status"] not in {"pending", "running"} or row["attempt"] != claim.expected_attempt
                or row["attempt"] >= row["max_attempts"] or now < due):
            raise HTTPException(409, detail={"code": "job_unavailable"})
        claimed = queue.claim(job_id, claim.claim_id, now + timedelta(seconds=claim.lease_seconds))
        if claimed is None:
            raise HTTPException(409, detail={"code": "job_unavailable"})
        result = LeasedJob.model_validate(claimed)
    events.labels("claimed").inc()
    wait_seconds.observe((now - due).total_seconds())
    return result


def result_view(row):
    status = "retry_scheduled" if row["status"] == "pending" else row["status"]
    return JobResult(id=row["id"], attempt=row["attempt"], status=status, not_before=row["not_before"])


@router.post("/{job_id}/result", response_model=JobResult)
def finish_job(job_id: UUID, body: JobOutcome, response: Response, connector: Connector):
    response.headers["Cache-Control"] = "no-store"
    tenant, channel = connector
    with session_scope(tenant_id=tenant) as session:
        queue = ConnectorJobsRepository(session, tenant, channel)
        row = queue.lock_job(job_id)
        if row is None:
            raise HTTPException(404, detail={"code": "job_not_found"})
        if row["claim_id"] != body.claim_id or row["attempt"] != body.attempt:
            raise HTTPException(409, detail={"code": "job_lease_mismatch"})
        outcome = body.model_dump(include={"outcome", "data"})
        if row["outcome"] is not None:
            if canonical(row["outcome"]) == canonical(outcome):
                return result_view(row)
            raise HTTPException(409, detail={"code": "job_result_conflict"})
        now = queue.clock()
        if row["status"] != "running" or now >= row["lease_end"]:
            raise HTTPException(409, detail={"code": "job_lease_expired"})
        status = "succeeded" if body.outcome == "succeeded" else "failed"
        due = now
        if body.outcome == "retry" and row["attempt"] < row["max_attempts"]:
            status = "pending"
            ceiling = min(600, 5 * 2 ** row["attempt"])
            due += timedelta(seconds=uniform(ceiling / 2, ceiling))
        result = result_view(queue.finish(job_id, status, outcome, due))
    events.labels(result.status).inc()
    return result


@router.get("/dead-letter/{tenant_id}/{channel}", response_model=list[DeadLetter], dependencies=[Depends(_operator_secret)])
def dead_letters(tenant_id: TenantId, channel: Channel, response: Response,
                 limit: Annotated[int, Query(ge=1, le=100)] = 20, offset: Annotated[int, Query(ge=0)] = 0):
    response.headers["Cache-Control"] = "no-store"
    with session_scope(tenant_id=tenant_id) as session:
        queue = ConnectorJobsRepository(session, tenant_id, channel)
        return [DeadLetter.model_validate(row) for row in queue.dead_letters(limit, offset)]
