from __future__ import annotations

import base64
import binascii
import hmac
import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import text

from ..db import session_scope

router = APIRouter(tags=["integrations"])
_UTC_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)")
_SIGNED_CURSOR = re.compile(r"([A-Za-z0-9_-]+)\.([a-f0-9]{64})")
_MAX_CURSOR_LENGTH = 1024
_SAVED_FEE = re.compile(r"[0-9]{1,10}(?:\.[0-9]{1,2})?")

# Read order versions, their lines and the upper bound in one PostgreSQL statement.
# First choose orders, then attach lines so pagination never splits an order.
_ORDER_PAGE = text("""
    WITH boundary AS (
        SELECT COALESCE(CAST(:watermark AS timestamptz), statement_timestamp()) AS watermark
    ), candidates AS MATERIALIZED (
        SELECT o.id, o.updated_at, o.status, o.channel, o.total
        FROM orders o CROSS JOIN boundary b
        WHERE o.tenant_id = :tenant AND o.updated_at <= b.watermark
          AND (CAST(:updated_since AS timestamptz) IS NULL OR o.updated_at > :updated_since)
          AND (CAST(:after_id AS varchar) IS NULL OR (o.updated_at, o.id) > (:after_at, :after_id))
        ORDER BY o.updated_at, o.id
        LIMIT :fetch_limit
    ), page AS (
        SELECT * FROM candidates ORDER BY updated_at, id LIMIT :limit
    )
    SELECT b.watermark, (SELECT count(*) FROM candidates) > :limit AS has_more,
           p.id, p.updated_at, p.status, p.channel, p.total,
           COALESCE(reservation.currency, quote.terms->>'currency') AS currency,
           CASE WHEN delivery.shipping->>'method' IN ('delivery', 'carrier')
                THEN delivery.shipping->>'fee' END AS shipping_fee,
           item.offer_id, item.qty, item.price
    FROM boundary b
    LEFT JOIN page p ON true
    LEFT JOIN agent_stock_reservations reservation
        ON reservation.tenant_id = :tenant AND reservation.order_id = p.id
    LEFT JOIN agent_checkout_quotes quote
        ON quote.tenant_id = :tenant AND quote.order_id = p.id
    LEFT JOIN order_deliveries delivery ON delivery.tenant_id = :tenant AND delivery.order_id = p.id
    LEFT JOIN order_items item ON item.tenant_id = :tenant AND item.order_id = p.id
    ORDER BY p.updated_at, p.id, item.id
""")


class IntegrationOrderItem(BaseModel):
    offer_id: str
    qty: str
    price: str | None


class IntegrationOrder(BaseModel):
    id: str
    updated_at: datetime
    status: str
    channel: str | None
    total: str | None
    currency: str | None
    shipping_fee: str | None = None
    items: list[IntegrationOrderItem]


class IntegrationOrdersPage(BaseModel):
    orders: list[IntegrationOrder]
    next_cursor: str | None
    watermark: datetime


@dataclass(frozen=True)
class OrderCursor:
    updated_since: datetime | None
    watermark: datetime
    after_at: datetime
    after_id: str


def _parse_utc(value: str) -> datetime:
    if not isinstance(value, str) or not _UTC_TIMESTAMP.fullmatch(value):
        raise ValueError("Expected a UTC timestamp")
    return datetime.fromisoformat(value)


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _signature(secret: bytes, tenant_id: str, payload: str) -> str:
    signed = b"integration-orders/v1\0" + tenant_id.encode() + b"\0" + payload.encode("ascii")
    return hmac.digest(secret, signed, "sha256").hex()


def _encode_cursor(secret: bytes, tenant_id: str, position: OrderCursor) -> str:
    fields = [
        _utc(position.updated_since) if position.updated_since is not None else None,
        _utc(position.watermark),
        _utc(position.after_at),
        position.after_id,
    ]
    payload = base64.urlsafe_b64encode(json.dumps(fields, separators=(",", ":"), ensure_ascii=False).encode())
    encoded = payload.rstrip(b"=").decode("ascii")
    return f"{encoded}.{_signature(secret, tenant_id, encoded)}"


def _read_cursor(secret: bytes, tenant_id: str, cursor: str) -> OrderCursor:
    match = _SIGNED_CURSOR.fullmatch(cursor) if len(cursor) <= _MAX_CURSOR_LENGTH else None
    if match is None:
        raise ValueError("Invalid cursor")
    encoded, signature = match.groups()
    if not hmac.compare_digest(signature, _signature(secret, tenant_id, encoded)):
        raise ValueError("Invalid cursor")
    since_value, watermark_value, after_value, order_id = json.loads(
        base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    )
    since = _parse_utc(since_value) if since_value is not None else None
    watermark, after_at = _parse_utc(watermark_value), _parse_utc(after_value)
    if not isinstance(order_id, str) or not 1 <= len(order_id) <= 64:
        raise ValueError("Invalid cursor")
    if after_at > watermark or (since is not None and after_at <= since):
        raise ValueError("Invalid cursor")
    return OrderCursor(since, watermark, after_at, order_id)


@router.get(
    "/integrations/orders",
    operation_id="listIntegrationOrders",
    summary="Read order changes for a registered integration",
    response_model=IntegrationOrdersPage,
    response_model_exclude_unset=True,
)
def list_integration_orders(
    request: Request,
    response: Response,
    updated_since: str | None = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    cursor: str | None = None,
) -> IntegrationOrdersPage:
    tenant_id = getattr(request.state, "integration_tenant_id", None)
    if not tenant_id or not getattr(request.state, "integration_authorized", False):
        raise HTTPException(401, detail={"code": "integration_key_required"})
    secret = os.getenv("INTEGRATION_ORDERS_CURSOR_SECRET", "").encode()
    if len(secret) < 32 or not secret.strip():
        raise HTTPException(503, detail={"code": "integration_orders_unavailable"})
    try:
        since = _parse_utc(updated_since) if updated_since is not None else None
    except ValueError:
        raise HTTPException(400, detail={"code": "invalid_updated_since"}) from None
    position = None
    if cursor is not None:
        try:
            position = _read_cursor(secret, tenant_id, cursor)
        except (ValueError, TypeError, binascii.Error):
            raise HTTPException(400, detail={"code": "invalid_cursor"}) from None
        if since is not None and since != position.updated_since:
            raise HTTPException(400, detail={"code": "invalid_cursor"})
        since = position.updated_since

    with session_scope(tenant_id=tenant_id) as session:
        rows = session.execute(_ORDER_PAGE, {
            "tenant": tenant_id, "limit": limit, "fetch_limit": limit + 1,
            "updated_since": since, "watermark": position.watermark if position else None,
            "after_at": position.after_at if position else None,
            "after_id": position.after_id if position else None,
        }).all()
    boundary = rows[0]
    orders: dict[str, IntegrationOrder] = {}
    for row in rows:
        if row.id is None:
            continue
        if row.id not in orders:
            delivery = ({"shipping_fee": format(Decimal(row.shipping_fee), ".2f")}
                        if _SAVED_FEE.fullmatch(row.shipping_fee or "") else {})
            orders[row.id] = IntegrationOrder(
                id=row.id, updated_at=row.updated_at.astimezone(UTC),
                status=row.status, channel=row.channel,
                total=format(row.total, ".2f") if row.total is not None else None,
                currency=row.currency if re.fullmatch(r"[A-Z]{3}", row.currency or "") else None,
                items=[], **delivery,
            )
        if row.offer_id is not None:
            orders[row.id].items.append(IntegrationOrderItem(
                offer_id=row.offer_id, qty=format(row.qty, ".3f"),
                price=format(row.price, ".2f") if row.price is not None else None,
            ))
    next_cursor = None
    if boundary.has_more:
        last = orders[next(reversed(orders))]
        next_cursor = _encode_cursor(secret, tenant_id, OrderCursor(since, boundary.watermark, last.updated_at, last.id))
    response.headers["Cache-Control"] = "private, no-store"
    return IntegrationOrdersPage(
        orders=list(orders.values()), next_cursor=next_cursor, watermark=boundary.watermark.astimezone(UTC),
    )
