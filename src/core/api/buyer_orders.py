from datetime import datetime

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel
from sqlalchemy import select

from ..db import session_scope
from ..table_metadata import reflected_tables
from ..mw.tenant import get_tenant_id
from ..payments.schemas import RefundSummary
from ..repositories.payments import get_refund_summary
from .agent_checkout import BuyerBearer, fail, require_buyer
from .sale_terms import ORDER_ACCEPTANCE_HEADERS, SaleTermsRepository, set_acceptance_version

router = APIRouter(tags=["buyer-orders"], responses={401: {"description": "Buyer session required"}})


class BuyerOrderSummary(BaseModel):
    id: str
    status: str
    total: float | None
    created_at: datetime | None
    updated_at: datetime | None
    payment_status: str | None
    currency: str | None


class BuyerOrderItem(BaseModel):
    offer_id: str
    qty: float
    price: float | None


class BuyerOrderDetail(BuyerOrderSummary):
    items: list[BuyerOrderItem]
    refund_summary: RefundSummary | None = None


def _buyer_orders(session, credentials):
    buyer = require_buyer(session, credentials)
    orders, payments = reflected_tables(session, "orders", "payments")
    latest_payment = (
        select(payments.c.id)
        .where(payments.c.order_id == orders.c.id, payments.c.tenant_id == orders.c.tenant_id)
        .order_by(payments.c.created_at.desc(), payments.c.id.desc())
        .limit(1)
        .correlate(orders)
        .scalar_subquery()
    )
    statement = (
        select(
            orders.c.id, orders.c.status, orders.c.total, orders.c.created_at,
            orders.c.updated_at, payments.c.status.label("payment_status"), payments.c.currency,
            payments.c.id.label("payment_id"),
        )
        .select_from(orders.outerjoin(payments, payments.c.id == latest_payment))
        .where(orders.c.tenant_id == get_tenant_id(), orders.c.user_id == str(buyer["user_id"]))
    )
    return orders, statement


@router.get("/account/orders", response_model=list[BuyerOrderSummary])
def list_buyer_orders(
    response: Response,
    credentials: BuyerBearer,
    limit: int = Query(default=20, ge=1, le=100),
):
    with session_scope() as session:
        orders, statement = _buyer_orders(session, credentials)
        rows = session.execute(
            statement.order_by(orders.c.created_at.desc().nulls_last(), orders.c.id.desc()).limit(limit)
        ).mappings().all()
    response.headers["Cache-Control"] = "private, no-store"
    return rows


@router.get(
    "/orders/{order_id}",
    response_model=BuyerOrderDetail,
    responses={
        200: {"headers": ORDER_ACCEPTANCE_HEADERS},
        404: {"description": "Order not found in the buyer's shop"},
    },
)
def get_buyer_order(order_id: str, response: Response, credentials: BuyerBearer):
    tenant_id = get_tenant_id()
    with session_scope() as session:
        orders, statement = _buyer_orders(session, credentials)
        order = session.execute(statement.where(orders.c.id == order_id)).mappings().one_or_none()
        if order is None:
            fail(404, "order_not_found", "Order not found")

        items, = reflected_tables(session, "order_items")
        item_rows = session.execute(
            select(items.c.offer_id, items.c.qty, items.c.price)
            .where(items.c.order_id == order_id)
            .order_by(items.c.id)
        ).mappings().all()
        refund_summary = get_refund_summary(
            session, tenant_id=tenant_id, order_id=order_id, payment_id=order["payment_id"],
        )
        acceptance = SaleTermsRepository(session, tenant_id).find(order_id=order_id)
    response.headers["Cache-Control"] = "private, no-store"
    if acceptance is not None:
        set_acceptance_version(response, acceptance.version)
    return {**order, "items": item_rows, "refund_summary": refund_summary}
