from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Dict, List, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema
from sqlalchemy import text

from ..db import session_scope
from ..mw.tenant import get_tenant_id
from ..repositories.agent_stock import ON_PREM_CHECKOUT_KEY_PREFIX
from ..repositories.connector_jobs import MARKETPLACE_CHANNELS
from ..services.order_channels import BUILTIN_ORDER_CHANNELS
from .integration_orders import _parse_utc


class OrderStatusUpdate(BaseModel):
    id: str
    status: str
    tracking: str | None = None
    expected_updated_at: datetime | SkipJsonSchema[None] = None

    @field_validator("expected_updated_at", mode="before")
    @classmethod
    def validate_order_version(cls, value):
        # Only omission opts out. Never silently round a timestamp or accept null.
        return _parse_utc(value)

    @model_validator(mode="after")
    def validate_conditional_status(self):
        if self.expected_updated_at is not None and (
            not self.status.strip() or len(self.status) > 32 or not self.status.isprintable()
        ):
            raise ValueError("A conditional update requires a non-blank status of at most 32 printable characters")
        return self


class BatchError(BaseModel):
    index: int
    code: str
    message: str
    details: Dict[str, Any] | None = None


class BatchResult(BaseModel):
    succeeded: int
    failed: int
    errors: List[BatchError] | None = None


router = APIRouter(tags=["orders"])


MarketplaceStatus = Literal["new", "processing", "packed", "shipped", "ready_for_pickup", "delivered",
                            "cancelled", "partially_returned", "returned"]
MARKETPLACE_PROGRESS = {
    "new": 0, "paid": 0, "processing": 1, "packed": 2, "shipped": 3,
    "ready_for_pickup": 4, "delivered": 5, "partially_returned": 6, "returned": 7,
}


class MarketplaceObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Annotated[str, Field(min_length=1, max_length=64)]
    status: MarketplaceStatus


class MarketplaceStatusBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: str
    items: Annotated[list[MarketplaceObservation], Field(min_length=1, max_length=100)]


class MarketplaceBatchResult(BaseModel):
    updated: int = 0
    unchanged: int = 0
    stale: int = 0
    missing: int = 0


def advances_marketplace_order(previous, observed):
    if previous not in MARKETPLACE_PROGRESS:
        return False
    if observed == "cancelled":
        return MARKETPLACE_PROGRESS[previous] < MARKETPLACE_PROGRESS["delivered"]
    return MARKETPLACE_PROGRESS[observed] > MARKETPLACE_PROGRESS[previous]


@router.patch("/orders/marketplace-statuses:batch", response_model=MarketplaceBatchResult)
def marketplace_statuses_batch(batch: MarketplaceStatusBatch):
    observations = {item.id: item.status for item in batch.items}
    if batch.channel not in MARKETPLACE_CHANNELS or len(observations) != len(batch.items):
        raise HTTPException(status_code=422, detail={"code": "invalid_marketplace_status_batch"})
    tenant = get_tenant_id()
    scope = {"tenant": tenant, "channel": batch.channel}
    result = MarketplaceBatchResult()
    with session_scope(tenant_id=tenant) as session:
        rows = session.execute(text("""
            SELECT id, status FROM orders WHERE tenant_id=:tenant AND channel=:channel AND id=ANY(:ids)
            ORDER BY id FOR UPDATE
        """), {**scope, "ids": list(observations)})
        current = {row.id: row.status for row in rows}
        changes = []
        recorded = []
        for order_id, status in observations.items():
            previous = current.get(order_id)
            if previous is None:
                result.missing += 1
                continue
            data = {**scope, "id": order_id, "status": status}
            if previous == status:
                result.unchanged += 1
                outcome = "unchanged"
            elif advances_marketplace_order(previous, status):
                changes.append(data)
                outcome = "updated"
            else:
                result.stale += 1
                outcome = "stale"
            recorded.append({**data, "outcome": outcome})
        if changes:
            session.execute(text("""
                UPDATE orders SET status=:status, updated_at=clock_timestamp()
                WHERE tenant_id=:tenant AND channel=:channel AND id=:id
            """), changes)
        if recorded:
            session.execute(text("""
                INSERT INTO marketplace_order_observations
                    (order_id, tenant_id, channel, observed_status, observed_at, outcome)
                VALUES (:id, :tenant, :channel, :status, clock_timestamp(), :outcome)
                ON CONFLICT (order_id, tenant_id, channel) DO UPDATE SET
                    observed_status = excluded.observed_status,
                    observed_at = excluded.observed_at,
                    outcome = excluded.outcome
            """), recorded)
        result.updated = len(changes)
    return result


@router.patch(
    "/orders/statuses:batch",
    summary="Batch update order statuses / Пакетное обновление статусов",
    description=(
        "An optional expected_updated_at checks the order version under a row lock. "
        "Already applied statuses succeed without a write. Per-item errors include not_found and version_conflict."
    ),
    responses={200: {"description": "Batch result"}},
)
def orders_statuses_batch(items: List[OrderStatusUpdate]) -> Dict[str, Any]:
    errors: List[BatchError] = []
    tenant_id = get_tenant_id()
    with session_scope(tenant_id=tenant_id) as session:
        # Lock only writable orders in stable order, even for overlapping reversed batches.
        rows = session.execute(text("""
            SELECT id, status, updated_at FROM orders
            WHERE tenant_id=:tenant AND id=ANY(:ids)
              AND (channel IS NULL OR channel=ANY(:channels))
              AND NOT EXISTS (
                  SELECT 1 FROM agent_stock_reservations hold
                  WHERE hold.tenant_id=orders.tenant_id AND hold.order_id=orders.id
                    AND starts_with(hold.checkout_key, :offline_checkout_prefix)
              )
            ORDER BY id FOR UPDATE
        """), {"tenant": tenant_id, "ids": list({item.id for item in items}),
               "channels": list(BUILTIN_ORDER_CHANNELS),
               "offline_checkout_prefix": ON_PREM_CHECKOUT_KEY_PREFIX})
        versions = {row.id: (row.status, row.updated_at) for row in rows}
        for idx, item in enumerate(items):
            if item.id not in versions:
                errors.append(BatchError(index=idx, code="not_found", message="order_not_found"))
                continue
            status, updated_at = versions[item.id]
            if status == item.status:
                continue
            if item.expected_updated_at is not None and item.expected_updated_at != updated_at:
                errors.append(BatchError(index=idx, code="version_conflict", message="order_version_conflict"))
                continue
            # The preceding lock is held until commit. Keep a second occurrence
            # of the same ID in this batch consistent with the first update.
            changed = session.execute(text("""
                UPDATE orders SET status=:status,
                    updated_at=GREATEST(clock_timestamp(), updated_at + interval '1 microsecond')
                WHERE tenant_id=:tenant AND id=:id
                RETURNING updated_at
            """), {"tenant": tenant_id, "id": item.id, "status": item.status}).scalar_one()
            versions[item.id] = item.status, changed
    return BatchResult(succeeded=len(items) - len(errors), failed=len(errors), errors=errors or None).model_dump()
