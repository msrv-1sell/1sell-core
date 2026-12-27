from datetime import datetime

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel
from sqlalchemy import select

from ..db import session_scope
from ..table_metadata import reflected_tables
from ..mw.tenant import get_tenant_id
from ..payments.schemas import RefundSummary
from ..repositories.payments import get_refund_summary
from ..services.checkout_adapter_flow import merchant_delivery_money
from ..services.checkout_adapters import ClientMoney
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
    money: ClientMoney | None = None


class BuyerOrderItem(BaseModel):
    offer_id: str
    qty: float
    price: float | None


class BuyerOrderDetail(BuyerOrderSummary):
    items: list[BuyerOrderItem]
    refund_summary: RefundSummary | None = None


def _buyer_orders(session, credentials):
    buyer = require_buyer(session, credentials)
    orders, payments, delivery, reservation = reflected_tables(
        session, "orders", "payments", "order_deliveries", "agent_stock_reservations",
    )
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
            payments.c.id.label("payment_id"), delivery.c.shipping,
            reservation.c.currency.label("reserved_currency"),
        )
        .select_from(
            orders.outerjoin(payments, payments.c.id == latest_payment)
            .outerjoin(delivery, (delivery.c.tenant_id == orders.c.tenant_id) & (delivery.c.order_id == orders.c.id))
            .outerjoin(reservation, (reservation.c.tenant_id == orders.c.tenant_id) & (reservation.c.order_id == orders.c.id))
        )
        .where(orders.c.tenant_id == get_tenant_id(), orders.c.user_id == str(buyer["user_id"]))
    )
    return orders, statement


def _merchant_buyer_orders(session, tenant, rows):
    orders = [dict(row) for row in rows]
    accepted = merchant_delivery_money(session, tenant, [
        {**order, "currency": order["reserved_currency"] or order["currency"]} for order in orders
    ])
    for order in orders:
        amounts = accepted.get(order["id"])
        order.pop("shipping")
        order.pop("reserved_currency")
        order.pop("payment_id")
        if amounts is not None:
            total_money, _ = amounts
            order["currency"] = total_money["currency"]
            order["money"] = total_money
    return orders


@router.get("/account/orders", response_model=list[BuyerOrderSummary], response_model_exclude_unset=True)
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
        data = _merchant_buyer_orders(session, get_tenant_id(), rows)
    response.headers["Cache-Control"] = "private, no-store"
    return data


@router.get(
    "/orders/{order_id}",
    response_model=BuyerOrderDetail,
    response_model_exclude_unset=True,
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
            .where(items.c.tenant_id == tenant_id, items.c.order_id == order_id)
            .order_by(items.c.id)
        ).mappings().all()
        refund_summary = get_refund_summary(
            session, tenant_id=tenant_id, order_id=order_id, payment_id=order["payment_id"],
        )
        acceptance = SaleTermsRepository(session, tenant_id).find(order_id=order_id)
        data, = _merchant_buyer_orders(session, tenant_id, [order])
    response.headers["Cache-Control"] = "private, no-store"
    if acceptance is not None:
        set_acceptance_version(response, acceptance.version)
    return {**data, "items": item_rows, "refund_summary": refund_summary}
