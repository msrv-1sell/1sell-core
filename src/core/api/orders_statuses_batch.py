from __future__ import annotations

from typing import Annotated, Any, Dict, List, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import MetaData, Table, case, func, text, update

from ..db import session_scope
from ..mw.tenant import get_tenant_id
from ..repositories.connector_jobs import MARKETPLACE_CHANNELS
from ..services.order_channels import BUILTIN_ORDER_CHANNELS


class OrderStatusUpdate(BaseModel):
    id: str
    status: str
    tracking: str | None = None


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
        "English: Updates statuses of multiple orders. Not-found items are returned in errors.\n\n"
        "Русский: Обновляет статусы нескольких заказов. Отсутствующие заказы возвращаются в errors."
    ),
    responses={200: {"description": "Batch result"}},
)
def orders_statuses_batch(items: List[OrderStatusUpdate]) -> Dict[str, Any]:
    md = MetaData()
    succeeded = 0
    errors: List[BatchError] = []
    tenant_id = get_tenant_id()
    with session_scope(tenant_id=tenant_id) as s:
        t_orders = Table("orders", md, autoload_with=s.connection())
        for idx, it in enumerate(items):
            res = s.execute(
                update(t_orders).where(
                    t_orders.c.id == it.id,
                    t_orders.c.tenant_id == tenant_id,
                    t_orders.c.channel.is_(None) | t_orders.c.channel.in_(BUILTIN_ORDER_CHANNELS),
                ).values(
                    status=it.status,
                    updated_at=case(
                        (t_orders.c.status.is_distinct_from(it.status), func.clock_timestamp()),
                        else_=t_orders.c.updated_at,
                    ),
                )
            )
            if res.rowcount == 0:
                errors.append(BatchError(index=idx, code="not_found", message="order_not_found"))
            else:
                succeeded += 1
    return BatchResult(succeeded=succeeded, failed=len(errors), errors=errors or None).model_dump()


