import hashlib
import hmac
import json
import os
import re
from datetime import datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select

from ..db import session_scope
from ..mw.tenant import ON_PREM_CHECKOUT_PATH, on_prem_checkout_enabled
from ..payments.service import PaymentService
from ..repositories.agent_stock import (
    AgentStockRepository,
    GUEST_SESSION_PATTERN,
    ON_PREM_CHECKOUT_KEY_PREFIX,
    STOCK_HOLD_TTL,
    guest_session_matches,
)
from ..table_metadata import reflected_tables
from .orders_create import (
    OrderIn,
    OrderOut,
    _checkout_key,
    _storefront_quantities,
    _storefront_terms,
    _storefront_user,
    accepted_order_response,
    configured_shipping,
    lock_order_attempt,
    order_shipping,
    persist_order,
)
from .sale_terms import SaleTermsRepository, configured_sale_settings, set_acceptance_version


router = APIRouter(include_in_schema=False)
SECRET_FORMAT = re.compile(r"[0-9a-f]{64}")
ORDER_ID_FORMAT = re.compile(r"web-[A-Za-z0-9_-]{1,60}")
TENANT = "default"
UNSUPPORTED_FIELDS = {"shipping_quote_id", "pickup_point_code", "recipient_name", "recipient_phone", "recipient_address"}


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


@router.post(ON_PREM_CHECKOUT_PATH, response_model=OrderOut, status_code=201, dependencies=[Depends(require_checkout_service)])
def on_prem_checkout(payload: OrderIn, request: Request, response: Response) -> OrderOut:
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
        checkout_key = ON_PREM_CHECKOUT_KEY_PREFIX + key_hash[:64 - len(ON_PREM_CHECKOUT_KEY_PREFIX)]
        data = payload.model_dump(mode="json", exclude={"status", "channel", "total", "items"})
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
                hold is None or hold.checkout_key != checkout_key or hold.request_hash != request_hash
                or previous.user_id != buyer or (buyer is None and not guest_session_matches(hold, guest))
            ):
                raise HTTPException(409, detail={"code": "on_prem_checkout_conflict"})
            if hold.state == "held" and hold.due:
                PaymentService(session).cancel_unpaid_storefront_order(payload.id, stock, stock_state="expired")
                previous = session.execute(existing_order).mappings().one()
            recorded = terms.find(order_id=payload.id)
            if recorded is not None:
                set_acceptance_version(response, recorded.version)
            result = accepted_order_response(session, previous, hold.currency, include_contacts=buyer is not None)
            if guest:
                response.headers["X-Guest-Order-Session"] = guest
            return result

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
        result = persist_order(
            session, order_id=payload.id, tenant_id=TENANT, user_id=buyer, final_total=total, items=items,
            guest_email=payload.guest_email, guest_phone=payload.guest_phone, shipping=shipping,
            shipping_address_id=payload.shipping_address_id,
        )
        created_at = datetime.fromisoformat(result.created_at)
        stock.hold(
            payload.id, quantities, created_at + STOCK_HOLD_TTL, currency=currency,
            request_hash=request_hash, checkout_key=checkout_key,
        )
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
                payload.id, hashlib.sha256(guest.encode()).hexdigest(), created_at + timedelta(days=2),
            )
            response.headers["X-Guest-Order-Session"] = guest
            result.guest_email = None
            result.guest_phone = None
        return result
