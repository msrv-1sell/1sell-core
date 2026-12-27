from decimal import Decimal
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Header, Request, Response
from pydantic import BaseModel

from ..db import session_scope
from ..mw.tenant import get_tenant_id, integration_access_mode
from ..payments.checkout_config import (
    historic_payment, payment_retry_expired, require_new_payment_dispatch,
    reserved_payment_connector, resolve_storefront_payment,
)
from ..payments.connectors import get_connector
from ..payments.receipts import reserve_receipt
from ..payments.schemas import PaymentIntentCreateSchema, PaymentStatus, RefundSummary
from ..payments.service import TERMINAL_STATUSES, PaymentRetryWindowExpired, PaymentService
from ..repositories.payments import managed_carrier_order, payment_order
from ..repositories.agent_stock import AgentStockRepository, guest_session_matches, is_on_prem_checkout_hold
from ..repositories.payments import get_refund_summary
from ..services.checkout_provider_schemas import HISTORICAL_PAYMENT
from ..services.on_prem_manual_payment import snapshot_for_hold
from .agent_checkout import BuyerBearer, fail, require_buyer
from .sale_terms import ORDER_ACCEPTANCE_HEADERS, SaleTermsRepository, set_acceptance_version

router = APIRouter(tags=["buyer-orders"])
PATH = "/orders/{order_id}/checkout/payment"
GuestSession = Annotated[str | None, Header(alias="X-Guest-Order-Session")]


class RedirectAction(BaseModel):
    type: Literal["redirect"] = "redirect"
    redirect_url: str


class StorefrontOrderPayment(BaseModel):
    order_id: str
    payment_id: str | None
    payment_status: PaymentStatus | Literal["not_started", "unavailable", "reconciliation_required"]
    next_action: RedirectAction | None
    amount: Decimal
    currency: str
    reservation_state: Literal["held", "expired", "consumed", "released"]
    refund_summary: RefundSummary | None = None


def _owned_order(session, stock, order_id, request, credentials, guest_session, *, lock):
    buyer = None
    if request.headers.get("Authorization") is not None:
        buyer = str(require_buyer(session, credentials)["user_id"])
    elif not guest_session:
        fail(401, "unauthorized", "Buyer token or guest order session required")

    order = payment_order(session, order_id)
    hold = stock.get(order_id)
    if (
        order is None or order["tenant_id"] != stock.tenant_id or order["channel"] != "web"
        or hold is None or hold.currency is None
    ):
        fail(404, "order_not_found", "Order not found")

    if buyer is not None:
        owned = order["user_id"] == buyer
    else:
        owned = order["user_id"] is None and guest_session_matches(hold, guest_session)
    if not owned:
        fail(404, "order_not_found", "Order not found")
    if lock:
        order = payment_order(session, order_id, lock=True)
        hold = stock.get(order_id)
        if order is None or hold is None:
            fail(404, "order_not_found", "Order not found")
    return order, hold


def _dispatch(service, stock, order, hold, *, preferred_host):
    order_id = order["id"]
    if hold.payment_id is None:
        if order["total"] <= 0:
            return "unavailable"
        payment_id = f"pi_{uuid4().hex}"
        try:
            config = resolve_storefront_payment(stock.tenant_id, order_id=order_id, currency=hold.currency,
                                                session=service.session, preferred_host=preferred_host,
                                                adapter_id=HISTORICAL_PAYMENT)
            reserve_receipt(
                service.session, config.receipt, tenant_id=stock.tenant_id, order_id=order_id,
                payment_id=payment_id, total=order["total"], currency=hold.currency,
                record_disabled=historic_payment(config.provider), provider=config.provider,
            )
        except ValueError:
            return "unavailable"
        stock.reserve_payment(order_id, payment_id, order["total"], config)
        service.session.commit()
        service._get_order(order_id, lock=True)
        hold = stock.get(order_id)

    if service.repo.latest_id_for_order(order_id) is not None:
        return None
    if hold.state != "held" or (hold.due and not hold.dispatch_started):
        return None

    if historic_payment(hold.payment_provider):
        if payment_retry_expired(hold):
            return "reconciliation_required" if hold.dispatch_started else "unavailable"
        if not hold.dispatch_started:
            try:
                require_new_payment_dispatch(service.session, hold)
                reserved_payment_connector(hold, session=service.session).verify_shop()
            except ValueError:
                return "unavailable"
            stock.mark_dispatch(order_id)
            service.session.commit()
            service._get_order(order_id, lock=True)
            hold = stock.get(order_id)
            if not hold.dispatch_started or service.repo.latest_id_for_order(order_id) is not None:
                return None

    try:
        service.create_intent(
            PaymentIntentCreateSchema(order_id=order_id, amount=hold.payment_amount, currency=hold.currency),
            provider=hold.payment_provider, payment_id=hold.payment_id,
        )
    except PaymentRetryWindowExpired:
        return "reconciliation_required"
    except ValueError:
        return "pending" if hold.dispatch_started else "unavailable"
    return None


def _unstarted_status(session, order, hold, *, preferred_host) -> Literal["not_started", "unavailable"]:
    if order["total"] <= 0 or hold.due:
        return "unavailable"
    try:
        if hold.payment_id is None:
            resolve_storefront_payment(hold.tenant_id, order_id=order["id"], currency=hold.currency,
                                       session=session, preferred_host=preferred_host, adapter_id=HISTORICAL_PAYMENT)
        elif historic_payment(hold.payment_provider):
            if payment_retry_expired(hold):
                return "unavailable"
            require_new_payment_dispatch(session, hold)
            reserved_payment_connector(hold, session=session)
        else:
            get_connector(hold.payment_provider)
    except (ValueError, KeyError):
        return "unavailable"
    return "not_started"


def _payment(order_id, request, credentials, guest_session, *, start, response: Response | None = None):
    if integration_access_mode() != "saas":
        fail(404, "order_not_found", "Order not found")
    with session_scope() as session:
        service = PaymentService(session)
        stock = AgentStockRepository(session, get_tenant_id())
        order, hold = _owned_order(session, stock, order_id, request, credentials, guest_session, lock=start)
        managed = managed_carrier_order(session, stock.tenant_id, order_id)

        payment_id = service.repo.latest_id_for_order(order_id)
        status = None
        if start and payment_id is None and hold.state == "held" and (not hold.due or hold.dispatch_started):
            status = ("unavailable" if managed else
                      _dispatch(service, stock, order, hold, preferred_host=request.url.hostname))
            payment_id = service.repo.latest_id_for_order(order_id)
            session.commit()  # Release the order lock before acquiring a payment lock.
        elif start:
            session.commit()

        hold = stock.get(order_id)
        if hold.due:
            service.expire_storefront_stock(order_id, stock.tenant_id)
        elif payment_id and hold.payment_id == payment_id and historic_payment(hold.payment_provider):
            service.refresh_checkout_payment(hold)

        hold = stock.get(order_id)
        payment_id = service.repo.latest_id_for_order(order_id)
        row = service.repo.get_by_id(payment_id) if payment_id else None
        action = None
        if row:
            status = row["status"]
            candidate = row["next_action"] or {}
            if (
                status not in TERMINAL_STATUSES and hold.state == "held" and not hold.due
                and candidate.get("type") == "redirect" and candidate.get("redirect_url")
            ):
                action = RedirectAction(redirect_url=candidate["redirect_url"])
        elif hold.state != "held":
            status = "cancelled"
        elif hold.dispatch_started and payment_retry_expired(hold):
            status = "reconciliation_required"
        elif status is None:
            status = ("pending" if hold.dispatch_started else "unavailable" if managed else _unstarted_status(
                session, order, hold, preferred_host=request.url.hostname,
            ))

        result = StorefrontOrderPayment(
            order_id=order_id, payment_id=payment_id or hold.payment_id, payment_status=status,
            next_action=action, amount=row["amount"] if row else (hold.payment_amount or order["total"]),
            currency=hold.currency, reservation_state=hold.state,
            refund_summary=get_refund_summary(
                session, tenant_id=stock.tenant_id, order_id=order_id, payment_id=row["id"] if row else None,
            ),
        )
        acceptance = None
        if response is not None:
            acceptance = SaleTermsRepository(session, stock.tenant_id).find(order_id=order_id)
    if response is not None and acceptance is not None:
        set_acceptance_version(response, acceptance.version)
    return result


@router.post(PATH, response_model=StorefrontOrderPayment)
def start_order_payment(order_id: str, request: Request, credentials: BuyerBearer, guest_session: GuestSession = None):
    """Start or resume payment using the server's order terms and provider key."""
    return _payment(order_id, request, credentials, guest_session, start=True)


@router.get(PATH, response_model=StorefrontOrderPayment, responses={200: {"headers": ORDER_ACCEPTANCE_HEADERS}})
def get_order_payment(
    order_id: str, request: Request, response: Response, credentials: BuyerBearer, guest_session: GuestSession = None,
):
    """Read and reconcile a known payment after returning from the provider."""
    return _payment(order_id, request, credentials, guest_session, start=False, response=response)


@router.post("/orders/{order_id}/cancel")
def cancel_unpaid_order(order_id: str, request: Request, response: Response, credentials: BuyerBearer):
    """Cancel the buyer's unpaid storefront order and release its stock."""
    on_prem = integration_access_mode() == "on-prem"
    tenant_id = "default" if on_prem else get_tenant_id()
    with session_scope(tenant_id=tenant_id) as session:
        service = PaymentService(session)
        stock = AgentStockRepository(session, tenant_id)
        if on_prem and not is_on_prem_checkout_hold(stock.get(order_id)):
            fail(404, "order_not_found", "Order not found")
        guest_session = request.headers.get("X-Guest-Order-Session")
        saas_guest = not on_prem and request.headers.get("Authorization") is None
        if saas_guest and len(request.headers.getlist("X-Guest-Order-Session")) > 1:
            fail(401, "unauthorized", "Buyer token or guest order session required")
        order, hold = _owned_order(
            session, stock, order_id, request, credentials, guest_session, lock=True,
        )
        if saas_guest and not guest_session_matches(hold, guest_session):
            fail(404, "order_not_found", "Order not found")
        already_cancelled = order["status"] == "cancelled"
        if (not already_cancelled or saas_guest) and not unpaid_cancel_allowed(
            service, order, hold, on_prem=on_prem, saas_guest=saas_guest,
        ):
            fail(409, "order_cannot_be_cancelled", "Only unpaid orders can be cancelled")
        if not already_cancelled:
            service.cancel_unpaid_storefront_order(
                order_id, stock, stock_state="expired" if on_prem and hold.due else "released",
            )
    response.headers["Cache-Control"] = "private, no-store"
    return {"id": order_id, "status": "cancelled"}


def unpaid_cancel_allowed(service, order, hold, *, on_prem: bool, saas_guest: bool = False) -> bool:
    already_cancelled = order["status"] == "cancelled"
    manual = snapshot_for_hold(service.session, hold) if on_prem else None
    return (
        order["status"] in {"new", "cancelled"}
        and hold.state == ("released" if already_cancelled else "held")
        and not (saas_guest and not already_cancelled and hold.due)
        and not hold.dispatch_started and service.repo.latest_id_for_order(order["id"]) is None
        and (manual is None or manual["confirmed_at"] is None)
    )
