"""Sanitized integration state shared by the seller cabinet and its agents."""

from datetime import datetime
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import text

from ..repositories.connector_jobs import MARKETPLACE_CHANNELS, ConnectorJobsRepository, MarketplaceChannel

ImportReason = Literal[
    "seller_binding_mismatch", "provider_or_core_unavailable", "provider_or_core_http_error",
    "invalid_posting_or_mapping", "invalid_assembly_task_or_mapping", "invalid_market_order_or_mapping",
    "unsupported_marketplace_operation", "provider_action_unconfirmed", "lease_expired",
]
IMPORT_REASONS = get_args(ImportReason)
JobState = Literal["pending", "running", "retry_scheduled", "succeeded", "failed"]
SYNC_CHANNELS = frozenset(("1c", *MARKETPLACE_CHANNELS))


class OneCExchange(BaseModel):
    source: Literal["1c"] = "1c"
    operation: str
    last_attempt_at: datetime
    last_success_at: datetime | None
    last_http_status: int


class MarketplaceExchange(BaseModel):
    source: Literal["marketplace"] = "marketplace"
    channel: str
    marketplace_operation: Literal["import", "sync_statuses", "push_statuses"]
    status: JobState
    created_at: datetime
    last_success_at: datetime | None
    retry_at: datetime | None
    orders: int | None
    reason: ImportReason | None
    error_http_status: int | None
    attempt: int
    max_attempts: int
    queued: int
    running: int
    retrying: int
    last_success_counts: dict[str, int]


class Synchronizations(BaseModel):
    block: Literal["sync"] = "sync"
    records: list[OneCExchange | MarketplaceExchange]
    one_c_configured: bool | None


class SyncDetailQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={
        "oneOf": [
            {"required": ["order_id"], "properties": {"order_id": {"type": "string"}, "sku": {"type": "null"}}},
            {"required": ["sku"], "properties": {"order_id": {"type": "null"}, "sku": {"type": "string"}}},
        ],
    })

    order_id: Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"\S")] | None = None
    sku: Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"\S")] | None = None
    channel: MarketplaceChannel | None = None
    limit: int = Field(default=10, ge=1, le=20)

    @model_validator(mode="after")
    def require_one_filter(self):
        if (self.order_id is None) == (self.sku is None):
            raise ValueError("Supply exactly one of order_id or sku")
        return self


class SyncDetailBody(SyncDetailQuery):
    limit: int = Field(default=10, ge=1, le=20, strict=True)


class SyncObservation(BaseModel):
    order_id: str
    channel: MarketplaceChannel
    sku: str | None
    status: str
    observed_status: str | None
    observed_at: datetime | None
    outcome: Literal["updated", "unchanged", "stale"] | None


class SyncDetail(BaseModel):
    block: Literal["sync"] = "sync"
    detail: Literal[True] = True
    records: list[SyncObservation]
    has_more: bool


def detail_report(session, tenant_id: str, query: SyncDetailQuery) -> SyncDetail:
    rows = session.execute(text("""
        SELECT DISTINCT o.id AS order_id, o.channel, f.sku, o.status,
               observation.observed_status, observation.observed_at, observation.outcome
        FROM orders o
        LEFT JOIN order_items i ON i.tenant_id = o.tenant_id AND i.order_id = o.id
        LEFT JOIN (offers f JOIN products p ON p.id = f.product_id)
            ON p.tenant_id = o.tenant_id AND f.id = i.offer_id
        LEFT JOIN marketplace_order_observations observation
            ON observation.tenant_id = o.tenant_id AND observation.channel = o.channel AND observation.order_id = o.id
        WHERE o.tenant_id = :tenant AND o.channel = ANY(:channels)
          AND (:order_id IS NULL OR o.id = :order_id) AND (:sku IS NULL OR f.sku = :sku)
        ORDER BY order_id, f.sku
        LIMIT :limit
    """), {"tenant": tenant_id, "channels": [query.channel] if query.channel else list(MARKETPLACE_CHANNELS),
           "order_id": query.order_id, "sku": query.sku, "limit": query.limit + 1}).mappings().all()
    return SyncDetail(records=[SyncObservation(**row) for row in rows[:query.limit]], has_more=len(rows) > query.limit)


def safe_count(value) -> int | None:
    return value if type(value) is int and 0 <= value <= 2_147_483_647 else None


def marketplace_exchange(row) -> MarketplaceExchange:
    reason = row["reason"] if row["reason"] in IMPORT_REASONS else None
    retry_at = None
    if row["status"] == "retry_scheduled":
        retry_at = row["lease_end"] if reason == "lease_expired" else row["not_before"]
    status = row["error_http_status"]
    fields = {
        "import": ("last_success_orders", "present_after_conflict"),
        "sync_statuses": ("updated", "unchanged", "stale", "missing"),
        "push_statuses": (),
    }[row["operation"]]
    counts = {
        "orders" if field == "last_success_orders" else field: count
        for field in fields if (count := safe_count(row[field])) is not None
    }
    return MarketplaceExchange(
        channel=row["channel"], marketplace_operation=row["operation"], status=row["status"], created_at=row["created_at"],
        last_success_at=row["last_success_at"], retry_at=retry_at, orders=safe_count(row["orders"]), reason=reason,
        error_http_status=status if reason == "provider_or_core_http_error" and type(status) is int and 100 <= status <= 599 else None,
        attempt=row["attempt"], max_attempts=row["max_attempts"], queued=row["queued"], running=row["running"],
        retrying=row["retrying"], last_success_counts=counts,
    )


def report(session, tenant_id: str, *, channel: str | None = None) -> Synchronizations:
    records = []
    configured = None
    if channel in (None, "1c"):
        one_c = session.execute(text("""
            SELECT operation, last_attempt_at, last_success_at, last_http_status FROM one_c_exchange_status
            WHERE tenant_id = :tenant ORDER BY last_attempt_at DESC, operation
        """), {"tenant": tenant_id}).mappings().all()
        configured = session.scalar(text("""
            SELECT EXISTS (SELECT 1 FROM api_keys WHERE tenant_id = :tenant AND integration_source = '1c' AND enabled)
        """), {"tenant": tenant_id})
        records.extend(OneCExchange(**row) for row in one_c)
    if channel != "1c":
        marketplace = ConnectorJobsRepository.marketplace_status(session, tenant_id, channel=channel)
        records.extend(marketplace_exchange(row) for row in marketplace)
    return Synchronizations(records=records, one_c_configured=configured)
