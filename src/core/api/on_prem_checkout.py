import hashlib
import hmac
import json
import os
import re
from datetime import datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import Field, model_validator
from sqlalchemy import select

from ..db import session_scope
from ..mw.tenant import ON_PREM_CHECKOUT_PATH, integration_access_mode, on_prem_checkout_enabled
from ..payments.service import PaymentService
from ..repositories.agent_stock import (
    AgentStockRepository,
    GUEST_SESSION_PATTERN,
    ON_PREM_CHECKOUT_KEY_PREFIX,
    ON_PREM_MANUAL_CHECKOUT_PREFIX,
    guest_session_matches,
    is_on_prem_checkout_hold,
)
from ..repositories.idempotency import IdempotencyRepository
from ..services import on_prem_manual_payment as manual
from ..table_metadata import reflected_tables
from .orders_create import (
    OrderIn,
    OrderOut,
    ON_PREM_GUEST_RESULT_ENDPOINT,
    _checkout_key,
    _checkout_unavailable,
    _storefront_quantities,
    _storefront_terms,
    _storefront_user,
    accepted_order_response,
    configured_shipping,
    lock_order_attempt,
    on_prem_guest_result_binding,
    order_shipping,
    persist_order,
)
from .sale_terms import SaleTermsRepository, configured_sale_settings, set_acceptance_version
from .storefront_order_payment import unpaid_cancel_allowed


router = APIRouter(include_in_schema=False)
SECRET_FORMAT = re.compile(r"[0-9a-f]{64}")
ORDER_ID_FORMAT = re.compile(r"web-[A-Za-z0-9_-]{1,60}")
GENERATED_ORDER_ID = re.compile(r"order-(?:[0-9a-f]{12}|[0-9a-f]{48})")
TENANT = "default"
UNSUPPORTED_FIELDS = {"shipping_quote_id", "pickup_point_code", "recipient_name", "recipient_phone", "recipient_address"}


class CheckoutOrderIn(OrderIn):
    payment_method: manual.Method | None = None
    payment_settings_version: manual.Version | None = None

    @model_validator(mode="after")
    def complete_payment_selection(self):
        if (self.payment_method is None) != (self.payment_settings_version is None):
            raise ValueError("Send both fields of the payment selection")
        return self


class CheckoutOrderOut(OrderOut):
    manual_payment: dict | None = Field(default=None, exclude_if=lambda value: value is None)


def require_checkout_service(request: Request):
    expected = os.getenv("ON_PREM_CHECKOUT_SECRET", "")
    supplied = request.headers.getlist("X-1sell-Checkout-Secret")
    if (
        not on_prem_checkout_enabled()
        or not SECRET_FORMAT.fullmatch(expected)
        or len(supplied) != 1
        or not SECRET_FORMAT.fullmatch(supplied[0])
        or not hmac.compare_digest(expected, supplied[0])
    ):
        raise HTTPException(404, detail={"code": "on_prem_checkout_unavailable"})


def checkout_identity(session, request):
    if len(request.headers.getlist("Authorization")) > 1:
        raise HTTPException(401, detail={"code": "unauthorized"})
    buyer = _storefront_user(session, request)
    sessions = request.headers.getlist("X-Guest-Order-Session")
    if buyer is not None and not sessions:
        return buyer, None
    if buyer is None and len(sessions) == 1 and GUEST_SESSION_PATTERN.fullmatch(sessions[0]):
        return None, sessions[0]
    raise HTTPException(422, detail={"code": "guest_order_session_invalid"})


def _manual_shipping(payload, shipping):
    if payload.fulfillment_method == "pickup":
        if shipping is not None:
            raise HTTPException(422, detail={"code": "pickup_has_shipping_address"})
        return {"method": "pickup"}
    if (shipping is None and payload.fulfillment_method == "delivery") or (
        shipping is not None and not shipping["address"]["display"].strip()
    ):
        raise HTTPException(422, detail={"code": "shipping_address_required"})
    return {**shipping, "method": "delivery"} if shipping is not None else None


@router.get("/internal/on-prem/checkout-options", dependencies=[Depends(require_checkout_service)])
def on_prem_checkout_options():
    with session_scope(tenant_id=TENANT) as session:
        settings = manual.settings(session)
    return {
        "version": settings.version,
        "methods": [
            {"method": method, "reserve_hours": option.reserve_hours}
            for method, option in (("on_receipt", settings.on_receipt), ("bank_transfer", settings.bank_transfer))
            if option.enabled
        ],
    }


@router.get("/internal/on-prem/orders/{order_id}/manual-payment", dependencies=[Depends(require_checkout_service)])
def read_on_prem_payment(order_id: str, request: Request):
    with session_scope(tenant_id=TENANT) as session:
        buyer, guest = checkout_identity(session, request)
        stock = AgentStockRepository(session, TENANT)
        orders, = reflected_tables(session, "orders")
        order = session.execute(select(orders.c.user_id).where(
            orders.c.id == order_id, orders.c.tenant_id == TENANT, orders.c.channel == "web",
        )).one_or_none()
        hold = stock.get(order_id)
        if order is None or order.user_id != buyer or (buyer is None and not guest_session_matches(hold, guest)):
            raise HTTPException(404, detail={"code": "order_not_found"})
        snapshot = manual.snapshot_for_hold(session, hold)
        if snapshot is None:
            raise HTTPException(404, detail={"code": "order_not_found"})
        return {"order_id": order_id, "manual_payment": manual.payment_view(snapshot, hold, include_instructions=True)}


@router.get("/internal/on-prem/orders/{order_id}/checkout-result")
def read_guest_checkout_result(order_id: str, request: Request, response: Response):
    sessions = request.headers.getlist("X-Guest-Order-Session")
    if (
        integration_access_mode() != "on-prem" or request.headers.get("Authorization") is not None
        or not (ORDER_ID_FORMAT.fullmatch(order_id) or GENERATED_ORDER_ID.fullmatch(order_id))
        or len(sessions) != 1 or not GUEST_SESSION_PATTERN.fullmatch(sessions[0])
    ):
        raise _checkout_unavailable()
    guest = sessions[0]
    with session_scope(tenant_id=TENANT) as session:
        hold = AgentStockRepository(session, TENANT).get(order_id)
        if is_on_prem_checkout_hold(hold):
            if not guest_session_matches(hold, guest):
                raise _checkout_unavailable()
            currency = hold.currency
        else:
            receipt = IdempotencyRepository(session).get_valid(
                order_id, ON_PREM_GUEST_RESULT_ENDPOINT, None, on_prem_guest_result_binding(guest),
            )
            if receipt is None or receipt["response_data"] != {"id": order_id}:
                raise _checkout_unavailable()
            currency = None
        orders, = reflected_tables(session, "orders")
        order = session.execute(select(orders).where(
            orders.c.id == order_id, orders.c.tenant_id == TENANT, orders.c.channel == "web", orders.c.user_id.is_(None),
        )).mappings().one_or_none()
        if order is None:
            raise _checkout_unavailable()
        recorded = SaleTermsRepository(session, TENANT).find(order_id=order_id)
        if recorded is not None:
            set_acceptance_version(response, recorded.version)
        result = accepted_order_response(session, order, currency, include_contacts=False)
        return {
            **result.model_dump(include={"id", "status", "channel", "total", "currency", "created_at", "items"}),
            "sale_terms_version": recorded.version if recorded else None,
            "can_cancel": is_on_prem_checkout_hold(hold) and order.status == "new" and unpaid_cancel_allowed(
                PaymentService(session), order, hold, on_prem=True,
            ),
        }


@router.post(ON_PREM_CHECKOUT_PATH, response_model=CheckoutOrderOut, status_code=201,
             dependencies=[Depends(require_checkout_service)])
def on_prem_checkout(payload: CheckoutOrderIn, request: Request, response: Response) -> CheckoutOrderOut:
    key = request.headers.getlist("Idempotency-Key")
    if payload.id is None or not ORDER_ID_FORMAT.fullmatch(payload.id) or key != [payload.id]:
        raise HTTPException(422, detail={"code": "on_prem_checkout_attempt_invalid"})
    if payload.fulfillment_method == "carrier" or any(getattr(payload, name) is not None for name in UNSUPPORTED_FIELDS):
        raise HTTPException(422, detail={"code": "carrier_requires_saas"})
    if payload.shipping is not None and payload.shipping_address_id is not None:
        raise HTTPException(422, detail={"code": "multiple_shipping_addresses"})

    with session_scope(tenant_id=TENANT) as session:
        buyer, guest = checkout_identity(session, request)
        lock_order_attempt(session, TENANT, payload.id, payload.id)
        key_hash = _checkout_key(buyer, payload.id)
        legacy_key = ON_PREM_CHECKOUT_KEY_PREFIX + key_hash[:64 - len(ON_PREM_CHECKOUT_KEY_PREFIX)]
        checkout_key = ON_PREM_MANUAL_CHECKOUT_PREFIX + key_hash[:64 - len(ON_PREM_MANUAL_CHECKOUT_PREFIX)]
        data = payload.model_dump(
            mode="json", exclude={"status", "channel", "total", "items", "payment_method", "payment_settings_version"},
        )
        if payload.payment_method is not None:
            data.update(payment_method=payload.payment_method, payment_settings_version=payload.payment_settings_version)
        data["items"] = [item.model_dump(exclude={"price"}) for item in payload.items]
        request_hash = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

        stock = AgentStockRepository(session, TENANT)
        terms = SaleTermsRepository(session, TENANT)
        orders, = reflected_tables(session, "orders")
        existing_order = select(orders).where(
            orders.c.id == payload.id, orders.c.tenant_id == TENANT,
        ).with_for_update(key_share=True)
        previous = session.execute(existing_order).mappings().one_or_none()
        if previous is not None:
            hold = stock.get(payload.id)
            if (
                hold is None or hold.checkout_key not in (legacy_key, checkout_key) or hold.request_hash != request_hash
                or previous.user_id != buyer or (buyer is None and not guest_session_matches(hold, guest))
            ):
                raise HTTPException(409, detail={"code": "on_prem_checkout_conflict"})
            snapshot = manual.snapshot_for_hold(session, hold)
            if hold.state == "held" and hold.due and (snapshot is None or snapshot["confirmed_at"] is None):
                PaymentService(session).cancel_unpaid_storefront_order(payload.id, stock, stock_state="expired")
                previous = session.execute(existing_order).mappings().one()
                hold = stock.get(payload.id)
            recorded = terms.find(order_id=payload.id)
            if recorded is not None:
                set_acceptance_version(response, recorded.version)
            result = accepted_order_response(session, previous, hold.currency, include_contacts=buyer is not None)
            if guest:
                response.headers["X-Guest-Order-Session"] = guest
            return CheckoutOrderOut(
                **result.model_dump(), manual_payment=manual.payment_view(snapshot, hold, include_instructions=True) if snapshot else None,
            )

        method, version, option = manual.checkout_method(session, payload.payment_method, payload.payment_settings_version)
        current = terms.current()
        terms.validate(payload.sale_terms_acceptance, current)
        shipping = order_shipping(session, payload, buyer, TENANT)
        quantities = _storefront_quantities(payload.items)
        items, total, currency = _storefront_terms(session, TENANT, payload.items, quantities)
        if current is not None and current.settings is not None:
            if configured_sale_settings(current) is None:
                raise HTTPException(409, detail={"code": "sale_terms_configuration_invalid"})
            shipping, fee = configured_shipping(
                current, payload.fulfillment_method, shipping, payload.shipping_address_id, currency,
            )
            total += fee
            if total > Decimal("9999999999.99"):
                raise HTTPException(422, detail={"code": "invalid_order_total"})
        else:
            shipping = _manual_shipping(payload, shipping)
        if method == "bank_transfer" and total <= 0:
            raise manual.payment_error(409, "manual_payment_method_unavailable")
        result = persist_order(
            session, order_id=payload.id, tenant_id=TENANT, user_id=buyer, final_total=total, items=items,
            guest_email=payload.guest_email, guest_phone=payload.guest_phone, shipping=shipping,
            shipping_address_id=payload.shipping_address_id,
        )
        created_at = datetime.fromisoformat(result.created_at)
        expiry = created_at + timedelta(hours=option.reserve_hours)
        stock.hold(
            payload.id, quantities, expiry, currency=currency,
            request_hash=request_hash, checkout_key=checkout_key,
        )
        manual.record_snapshot(session, payload.id, method, version, option, expiry, total, currency)
        if current is not None:
            terms.record(current, created_at, order_id=payload.id, request_hash=request_hash)
            set_acceptance_version(response, current.version)
        result.currency = currency
        result.items = [
            {**line, "price": float(line["price"]), "qty": float(line["qty"]), "total": float(line["total"])}
            for line in items
        ]
        if guest:
            stock.bind_guest_session(
                payload.id, hashlib.sha256(guest.encode()).hexdigest(), expiry + timedelta(days=2),
            )
            response.headers["X-Guest-Order-Session"] = guest
            result.guest_email = None
            result.guest_phone = None
        hold = stock.get(payload.id)
        snapshot = manual.snapshot_for_hold(session, hold)
        return CheckoutOrderOut(**result.model_dump(), manual_payment=manual.payment_view(snapshot, hold, include_instructions=True))
