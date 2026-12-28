from __future__ import annotations

import hashlib
import json
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException, Header, Request, Response  # type: ignore[import]
from pydantic import BaseModel, Field  # type: ignore[import]
from sqlalchemy import func, insert, select  # type: ignore[import]

from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..db import session_scope
from ..table_metadata import reflected_tables
from ..repositories.access_tokens import AccessTokensRepository
from ..repositories.agent_checkout import AgentCheckoutRepository
from ..repositories.agent_stock import AgentStockRepository, GUEST_SESSION_PATTERN, STOCK_HOLD_TTL, guest_session_matches
from ..repositories.idempotency import IdempotencyRepository
from ..repositories.user_addresses import UserAddressesRepository
from ..mw.tenant import get_tenant_id, integration_access_mode, on_prem_checkout_enabled, storefront_tenant
from ..services import checkout_adapter_flow, checkout_adapters
from ..services.checkout_provider_schemas import HISTORICAL_CARRIER
from ..services.checkout_shipping import shipping_for_order
from ..services.hosting import lock_hosting, order_slot_available
from .sale_terms import SaleTermsAcceptance, SaleTermsRepository, configured_sale_settings, set_acceptance_version
from ..services.saas_legal import mode as legal_mode, require_sale_configuration, require_store_policy, store_access_error


class OrderItemIn(BaseModel):
    offer_id: str = Field(min_length=1, max_length=64)
    qty: float = Field(gt=0, le=999999)
    price: float | None = Field(None, ge=0)


class DeliveryAddress(BaseModel):
    display: str = Field(min_length=1, max_length=2048)


class OrderShipping(BaseModel):
    address: DeliveryAddress
    meta: dict[str, Any] = Field(default_factory=dict)


class OrderIn(BaseModel):
    id: str | None = Field(None, min_length=1, max_length=64)
    status: str = Field(default="new", min_length=1, max_length=32)
    channel: str | None = Field(None, max_length=32)
    total: float | None = Field(None, ge=0)
    items: List[OrderItemIn] = Field(min_length=1, max_length=100)
    # Дополнительные поля для гостевых заказов
    guest_email: str | None = Field(None, max_length=255)
    guest_phone: str | None = Field(None, max_length=20)
    shipping_address_id: int | None = Field(default=None, ge=1)
    shipping: OrderShipping | None = None
    fulfillment_method: Literal["delivery", "pickup", "carrier"] | None = None
    shipping_quote_id: str | None = Field(default=None, max_length=128)
    pickup_point_code: str | None = Field(default=None, max_length=64)
    recipient_name: str | None = Field(default=None, min_length=1, max_length=255, repr=False)
    recipient_phone: str | None = Field(default=None, max_length=16, repr=False)
    recipient_address: str | None = Field(default=None, min_length=1, max_length=255, repr=False)
    sale_terms_acceptance: SaleTermsAcceptance | None = None


class OrderOut(BaseModel):
    id: str
    status: str
    channel: str | None
    total: float | None
    user_id: str | None
    guest_email: str | None
    guest_phone: str | None
    shipping_address_id: int | None
    created_at: str
    items: List[Dict[str, Any]]
    currency: str | None = None


router = APIRouter(tags=["orders"])  # security добавляется middleware-ом
storefront_internal = APIRouter(prefix="/internal/v1/storefront", include_in_schema=False)


def _validate_offers_and_prices(session, items: List[OrderItemIn]) -> Dict[str, Any]:
    """Валидирует существование офферов и получает актуальные цены"""
    t_offers, t_products, t_prices, t_stocks = reflected_tables(session, "offers", "products", "prices", "stocks")

    offer_ids = [item.offer_id for item in items]

    # Проверяем существование офферов
    offers_query = (
        select(t_offers.c.id)
        .join(t_products, t_offers.c.product_id == t_products.c.id)
        .where(t_offers.c.id.in_(offer_ids), t_products.c.tenant_id == get_tenant_id())
    )
    existing_offers = set(session.scalars(offers_query))

    if any(offer_id not in existing_offers for offer_id in offer_ids):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_offers",
                "message": "One or more offers were not found",
            },
        )

    # Получаем актуальные цены
    prices_query = (
        select(t_prices)
        .where(t_prices.c.offer_id.in_(offer_ids))
        .where(t_prices.c.price_type == "regular")
    )
    prices = {
        row.offer_id: row for row in session.execute(prices_query).mappings().all()
    }

    # Получаем остатки
    stocks_query = (
        select(t_stocks)
        .where(t_stocks.c.offer_id.in_(offer_ids))
        .where(t_stocks.c.warehouse_id == "main")  # Основной склад
    )
    stocks = {
        row.offer_id: row for row in session.execute(stocks_query).mappings().all()
    }

    validated_items = []
    total_amount = 0.0

    for item in items:
        offer_id = item.offer_id
        price_data = prices.get(offer_id)
        stock_data = stocks.get(offer_id)

        # Используем переданную цену или актуальную из БД
        item_price = item.price
        if item_price is None:
            if price_data:
                item_price = float(price_data.amount)
            else:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "no_price",
                        "message": "An offer has no price",
                    },
                )

        # Проверяем остатки
        available_qty = float(stock_data.qty) if stock_data else 0.0
        if item.qty > available_qty:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "insufficient_stock",
                    "message": "Insufficient stock for an offer",
                },
            )

        item_total = item_price * item.qty
        total_amount += item_total

        validated_items.append(
            {
                "offer_id": offer_id,
                "qty": item.qty,
                "price": item_price,
                "total": item_total,
            }
        )

    return {"items": validated_items, "total": total_amount}


def _line_total(price, qty):
    return (price * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def configured_shipping(terms, method, shipping, address_id, currency):
    options = terms.settings["shipping"] if terms is not None and terms.settings is not None else None
    if options is None:
        if method is not None:
            raise HTTPException(409, detail={"code": "fulfillment_method_unavailable"})
        return shipping, Decimal(0)
    if method is None or options.get(method) is None:
        raise HTTPException(409, detail={"code": "fulfillment_method_unavailable"})
    if method == "pickup":
        if shipping is not None or address_id is not None:
            raise HTTPException(422, detail={"code": "pickup_has_shipping_address"})
        return {"method": "pickup", "fee": "0.00", "address": {"display": options["pickup"]}}, Decimal(0)
    if shipping is None or not shipping["address"]["display"].strip():
        raise HTTPException(422, detail={"code": "shipping_address_required"})
    fee = Decimal(options["delivery"]["fee"])
    if fee and currency != "RUB":
        raise HTTPException(422, detail={"code": "delivery_currency_mismatch"})
    return {**shipping, "method": "delivery", "fee": format(fee, ".2f")}, fee


def _storefront_quantities(items):
    quantities = {}
    for item in items:
        qty = Decimal(str(item.qty))
        if qty != qty.quantize(Decimal("0.001")):
            raise HTTPException(422, detail={"code": "invalid_quantity"})
        quantities[item.offer_id] = quantities.get(item.offer_id, Decimal(0)) + qty
    return quantities


def _storefront_terms(session, tenant_id, items, quantities):
    catalog = AgentCheckoutRepository(session, tenant_id)
    rows = {row.id: row for row in catalog.catalog_rows(quantities.keys(), [], lock=True)}
    currencies = set()
    for offer_id, qty in quantities.items():
        row = rows.get(offer_id)
        if row is None or row.qty is None or not row.qty.is_finite() or row.qty < qty:
            raise HTTPException(422, detail={"code": "insufficient_stock"})
        if row.amount is None or not row.amount.is_finite() or row.amount < 0:
            raise HTTPException(422, detail={"code": "no_price"})
        if not re.fullmatch(r"[A-Z]{3}", row.currency or ""):
            raise HTTPException(422, detail={"code": "invalid_currency"})
        currencies.add(row.currency)
    if len(currencies) != 1:
        raise HTTPException(422, detail={"code": "currency_mismatch"})

    lines = []
    for item in items:
        qty = Decimal(str(item.qty))
        price = rows[item.offer_id].amount
        lines.append({
            "offer_id": item.offer_id, "qty": qty, "price": price, "total": _line_total(price, qty),
        })
    total = sum(line["total"] for line in lines)
    if total > Decimal("9999999999.99"):
        raise HTTPException(422, detail={"code": "invalid_order_total"})
    return lines, total, currencies.pop()


def _storefront_user(session, request):
    authorization = request.headers.get("Authorization")
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    buyer = AccessTokensRepository(session).get_valid(token) if scheme == "Bearer" and token else None
    if buyer is None:
        raise HTTPException(401, detail={"code": "unauthorized"})
    return str(buyer["user_id"])


def order_shipping(session, payload, user_id, tenant_id):
    shipping = payload.shipping.model_dump() if payload.shipping else None
    if payload.shipping_address_id is None:
        return shipping
    if not user_id:
        raise HTTPException(status_code=400, detail="address_requires_user")
    try:
        user_id_int = int(user_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid_user_id") from exc
    addresses = UserAddressesRepository(session)
    address = addresses.get_for_user(payload.shipping_address_id, user_id_int, tenant_id)
    if not address:
        raise HTTPException(status_code=404, detail="address_not_found")
    addresses.touch_last_used(payload.shipping_address_id, user_id_int, tenant_id)
    if shipping is not None:
        return shipping
    fields = ("country", "postal_code", "region", "city", "street", "house", "block", "apartment")
    return {
        "address": {"display": address["display"]},
        "meta": {**address["meta"], **{field: address[field] for field in fields if address[field] is not None}},
    }


def persist_order(
    s, *, order_id, tenant_id, user_id, final_total, items,
    status="new", channel="web", guest_email=None, guest_phone=None, shipping_address_id=None,
    shipping=None,
) -> OrderOut:
    t_orders, t_items = reflected_tables(s, "orders", "order_items")
    saas = integration_access_mode() == "saas"
    if saas:
        lock_hosting(s, tenant_id)
    current_time = datetime.now(timezone.utc)
    if saas and not order_slot_available(s, tenant_id, current_time):
        raise HTTPException(409, detail={"code": "hosting_order_limit_reached"})

    inserted = s.execute(
        pg_insert(t_orders).values(
            id=order_id,
            tenant_id=tenant_id,
            status=status,
            channel=channel,
            total=final_total,
            user_id=user_id,
            guest_email=guest_email,
            guest_phone=guest_phone,
            created_at=current_time,
            updated_at=current_time,
        ).on_conflict_do_nothing(index_elements=[t_orders.c.id]).returning(t_orders.c.id)
    ).scalar_one_or_none()
    if inserted is None:
        raise HTTPException(status_code=409, detail="Order already exists")

    if shipping is not None:
        delivery, = reflected_tables(s, "order_deliveries")
        s.execute(delivery.insert().values(
            tenant_id=tenant_id, order_id=order_id, shipping_address_id=shipping_address_id,
            shipping=shipping,
        ))

    for item_data in items:
        s.execute(
            insert(t_items).values(
                order_id=order_id,
                tenant_id=tenant_id,
                offer_id=item_data["offer_id"],
                qty=item_data["qty"],
                price=item_data["price"],
            )
        )

    return OrderOut(
        id=order_id,
        status=status,
        channel=channel,
        total=final_total,
        user_id=user_id,
        guest_email=guest_email,
        guest_phone=guest_phone,
        shipping_address_id=shipping_address_id,
        created_at=current_time.isoformat(),
        items=items,
    )


def accepted_order_response(session, order, currency=None, *, include_contacts=True):
    items, delivery = reflected_tables(session, "order_items", "order_deliveries")
    address_id = None
    if include_contacts:
        address_id = session.scalar(select(delivery.c.shipping_address_id).where(
            delivery.c.tenant_id == order.tenant_id, delivery.c.order_id == order.id,
        ))
    lines = session.execute(select(items.c.offer_id, items.c.qty, items.c.price).where(
        items.c.tenant_id == order.tenant_id, items.c.order_id == order.id,
    ).order_by(items.c.id)).all()
    return OrderOut(
        **({"currency": currency} if currency is not None else {}),
        id=order.id, status=order.status, channel=order.channel, total=order.total,
        user_id=order.user_id if include_contacts else None,
        guest_email=order.guest_email if include_contacts else None,
        guest_phone=order.guest_phone if include_contacts else None,
        shipping_address_id=address_id, created_at=order.created_at.astimezone(timezone.utc).isoformat(),
        items=[{
            "offer_id": line.offer_id, "qty": float(line.qty), "price": float(line.price),
            "total": (
                float(_line_total(line.price, line.qty)) if currency is not None
                else float(line.qty) * float(line.price)
            ),
        } for line in lines],
    )


def _tenant_idempotency_key(tenant_id, key):
    return hashlib.sha256(json.dumps([tenant_id, key]).encode()).hexdigest() if key and tenant_id != "default" else key


def _checkout_key(user_id, key):
    return hashlib.sha256(json.dumps([user_id, key]).encode()).hexdigest() if key else None


def lock_order_attempt(session, tenant_id, key, order_id):
    if key:
        lock_key = json.dumps(["create_order", tenant_id, key])
        session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(lock_key, 0))))
    if order_id is not None:
        lock_key = json.dumps(["order_id", order_id])
        session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(lock_key, 0))))


ORDER_CREATE_ENDPOINT = "POST /orders"
ON_PREM_GUEST_RESULT_ENDPOINT = "GET /internal/on-prem/orders/checkout-result"


def on_prem_guest_result_binding(guest_session: str) -> dict:
    return {"guest_session_hash": hashlib.sha256(guest_session.encode()).hexdigest()}


def _legacy_idempotency_request(payload, order_id, user_id, request_hash):
    if request_hash is not None:
        return {"sale_terms_request_hash": request_hash}
    data = {
        "order_id": order_id,
        "items": [item.model_dump() for item in payload.items],
        "user_id": user_id,
        "guest_email": payload.guest_email,
        "guest_phone": payload.guest_phone,
    }
    if payload.shipping is not None:
        data["shipping"] = payload.shipping.model_dump()
    return data


def _order_replay_conflict():
    return HTTPException(409, detail={"code": "order_idempotency_conflict"})


def _on_prem_checkout_required():
    return HTTPException(409, detail={"code": "on_prem_checkout_required"})


def _on_prem_order_replay(repository, key, user_id, payload, request_hash, *, caller, guest_session):
    data = {"order": payload.model_dump(mode="json"), "caller": caller}
    if guest_session:
        data["guest_session_hash"] = hashlib.sha256(guest_session.encode()).hexdigest()

    rows = repository.find_for_key(key, ORDER_CREATE_ENDPOINT, user_id)
    if not rows:
        return data, None
    if len(rows) != 1 or (caller == "guest" and not guest_session):
        raise _order_replay_conflict()

    cached = repository.get_valid(key, ORDER_CREATE_ENDPOINT, user_id, data)
    if cached is not None:
        return data, cached
    if caller == "guest":
        # A legacy guest record has no binding to a browser session.
        raise _order_replay_conflict()

    previous = json.loads(rows[0]["response_data"] or "{}")
    generated_id = previous.get("id")
    length = 48 if request_hash is not None else 12
    if (
        not isinstance(generated_id, str)
        or not re.fullmatch(rf"order-[0-9a-f]{{{length}}}", generated_id)
        or previous.get("status") != payload.status
        or previous.get("channel") != (payload.channel or "web")
        or previous.get("shipping_address_id") != payload.shipping_address_id
        or (payload.total is not None and previous.get("total") != payload.total)
    ):
        raise _order_replay_conflict()
    # Older records included the generated ID in the hashed request.
    legacy = _legacy_idempotency_request(payload, generated_id, user_id, request_hash)
    cached = repository.get_valid(key, ORDER_CREATE_ENDPOINT, user_id, legacy)
    if cached is None:
        raise _order_replay_conflict()
    return data, cached


def _checkout_unavailable():
    return HTTPException(404, detail={"code": "checkout_result_not_found"})


@storefront_internal.get("/checkout-admission")
def checkout_admission(request: Request, response: Response):
    tenant_id = storefront_tenant(request) if integration_access_mode() == "saas" else None
    response.headers["Cache-Control"] = "private, no-store"
    if not tenant_id or store_access_error(tenant_id):
        return {"allowed": False}
    if legal_mode() == "pilot":
        return {"allowed": True}
    with session_scope(tenant_id=tenant_id) as session:
        terms = SaleTermsRepository(session, tenant_id).current()
        return {"allowed": configured_sale_settings(terms) is not None}


@storefront_internal.get("/checkout-result")
def checkout_result(request: Request, response: Response, idempotency_key: Optional[str] = Header(alias="Idempotency-Key", default=None)):
    tenant_id = storefront_tenant(request) if integration_access_mode() == "saas" else None
    if not tenant_id or not idempotency_key:
        raise _checkout_unavailable()
    with session_scope(tenant_id=tenant_id) as session:
        try:
            buyer = _storefront_user(session, request)
        except HTTPException:
            raise _checkout_unavailable() from None
        guest_session = request.headers.get("X-Guest-Order-Session")
        if buyer is None and (not guest_session or not GUEST_SESSION_PATTERN.fullmatch(guest_session)):
            raise _checkout_unavailable()
        key = _checkout_key(buyer, _tenant_idempotency_key(tenant_id, idempotency_key))
        stock = AgentStockRepository(session, tenant_id)
        order_id = stock.find_checkout(key)
        hold = stock.get(order_id) if order_id is not None else None
        if hold is None or hold.currency is None or (buyer is None and not guest_session_matches(hold, guest_session)):
            raise _checkout_unavailable()
        orders, = reflected_tables(session, "orders")
        order = session.execute(select(orders).where(
            orders.c.id == order_id, orders.c.tenant_id == tenant_id, orders.c.channel == "web",
            orders.c.user_id == buyer,
        )).mappings().one_or_none()
        if order is None:
            raise _checkout_unavailable()
        recorded = SaleTermsRepository(session, tenant_id).find(order_id=order_id)
        if recorded is not None:
            set_acceptance_version(response, recorded.version)
        response.headers["Cache-Control"] = "private, no-store"
        result = accepted_order_response(session, order, hold.currency, include_contacts=False)
        return result.model_dump(include={"id", "status", "channel", "total", "currency", "created_at", "items"})


@router.post(
    "/orders",
    status_code=201,
    response_model_exclude_unset=True,
    summary="Create order / Создать заказ",
    description=(
        "English: Creates a new order with items. Supports both guest and authenticated users. "
        "Validates offers, prices, and stock availability. Supports Idempotency-Key.\n\n"
        "Русский: Создаёт новый заказ с позициями. Поддерживает гостевых и авторизованных пользователей. "
        "Валидирует офферы, цены и наличие остатков. Поддерживает Idempotency-Key."
    ),
    responses={
        201: {
            "description": "Created",
            "content": {
                "application/json": {"examples": {"ok": {"value": {"id": "o1"}}}}
            },
        },
        409: {"description": "Conflict"},
        422: {"description": "Validation error"},
    },
)
def create_order(
    payload: OrderIn,
    request: Request,
    response: Response,
    x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
) -> OrderOut:
    tenant_id = get_tenant_id()
    mode = integration_access_mode()
    storefront = mode == "saas" and getattr(request.state, "integration_tenant_id", None) is None
    integration_authorized = getattr(request.state, "integration_authorized", False)
    replay_only = on_prem_checkout_enabled() and not integration_authorized
    carrier = payload.fulfillment_method == "carrier"
    recipient = {field: getattr(payload, field) for field in ("recipient_name", "recipient_phone", "recipient_address")
                 if getattr(payload, field) is not None}
    quote_fields = {"shipping_quote_id", "pickup_point_code", "recipient_name", "recipient_phone", "recipient_address"}
    if carrier and not storefront:
        raise HTTPException(422, detail={"code": "carrier_requires_storefront"})
    if carrier and (payload.shipping is not None or payload.shipping_address_id is not None):
        raise HTTPException(422, detail={"code": "carrier_has_shipping_address"})
    if not carrier and (recipient or payload.shipping_quote_id is not None or payload.pickup_point_code is not None):
        raise HTTPException(422, detail={"code": "unexpected_shipping_quote"})
    if storefront or replay_only:
        response.headers["Cache-Control"] = "private, no-store"
    idempotency_key = _tenant_idempotency_key(tenant_id, idempotency_key)
    acceptance = payload.sale_terms_acceptance
    on_prem_generated = mode == "on-prem" and bool(idempotency_key) and payload.id is None
    order_id = payload.id or f"order-{uuid.uuid4().hex[:12]}"
    if payload.id is None and not storefront and acceptance is not None and idempotency_key:
        order_key = json.dumps([tenant_id, idempotency_key])
        order_id = f"order-{hashlib.sha256(order_key.encode()).hexdigest()[:48]}"

    with session_scope() as s:
        request_hash = None
        supplied_guest_session = None
        if on_prem_generated or replay_only:
            if integration_authorized:
                caller = "integration"
            else:
                buyer = _storefront_user(s, request)
                caller = "buyer" if buyer is not None else "guest"
                if buyer is not None or replay_only:
                    x_user_id = buyer
                if buyer is None:
                    supplied_guest_session = request.headers.get("X-Guest-Order-Session")
                    if replay_only and (not on_prem_generated or not supplied_guest_session):
                        raise _on_prem_checkout_required()
                    if supplied_guest_session is not None and not GUEST_SESSION_PATTERN.fullmatch(supplied_guest_session):
                        raise HTTPException(422, detail={"code": "guest_order_session_invalid"})
            response.headers["Cache-Control"] = "private, no-store"
        if acceptance is not None and not storefront:
            request_data = payload.model_dump(exclude={"sale_terms_acceptance", "fulfillment_method", *quote_fields})
            request_data.update(version=acceptance.version, user_id=x_user_id)
            request_hash = hashlib.sha256(json.dumps(request_data, sort_keys=True).encode()).hexdigest()

        if storefront:
            x_user_id = _storefront_user(s, request)
            if x_user_id is None:
                supplied_guest_session = request.headers.get("X-Guest-Order-Session")
            request_data = payload.model_dump(exclude={
                "sale_terms_acceptance", "status", "channel", "total", "items", "fulfillment_method", *quote_fields,
            })
            request_data.update(
                version=acceptance.version if acceptance is not None else None,
                user_id=x_user_id,
                items=[item.model_dump(exclude={"price"}) for item in payload.items],
            )
            if payload.fulfillment_method is not None:
                request_data["fulfillment_method"] = payload.fulfillment_method
            if carrier:
                request_data.update(shipping_quote_id=payload.shipping_quote_id, pickup_point_code=payload.pickup_point_code, **recipient)
            request_hash = hashlib.sha256(json.dumps(request_data, sort_keys=True).encode()).hexdigest()
        lock_order_attempt(s, tenant_id, idempotency_key, payload.id)

        sale_terms = SaleTermsRepository(s, tenant_id)
        if acceptance is not None and acceptance.tenant_id not in (None, tenant_id):
            sale_terms.validate(acceptance, None)
        stock = AgentStockRepository(s, tenant_id) if storefront else None
        checkout_key = _checkout_key(x_user_id, idempotency_key) if storefront else None
        if checkout_key:
            previous_id = stock.find_checkout(checkout_key)
            if previous_id is not None:
                order_id = previous_id
            elif payload.id is None:
                order_key = json.dumps([tenant_id, checkout_key])
                order_id = f"order-{hashlib.sha256(order_key.encode()).hexdigest()[:48]}"

        # Проверяем idempotency, если передан ключ
        if idempotency_key and not storefront:
            idempotency = IdempotencyRepository(s)
            if on_prem_generated:
                try:
                    request_data, existing = _on_prem_order_replay(
                        idempotency, idempotency_key, x_user_id, payload, request_hash,
                        caller=caller, guest_session=supplied_guest_session,
                    )
                except HTTPException as error:
                    if replay_only and caller == "guest" and error.status_code == 409:
                        raise _on_prem_checkout_required() from None
                    raise
            else:
                request_data = _legacy_idempotency_request(payload, order_id, x_user_id, request_hash)
                existing = idempotency.get_valid(idempotency_key, ORDER_CREATE_ENDPOINT, x_user_id, request_data)
            if existing:
                cached = OrderOut.model_validate({
                    key: value for key, value in existing["response_data"].items() if key != "currency"
                })
                if replay_only and (
                    cached.status != payload.status
                    or cached.channel != (payload.channel or "web")
                    or cached.shipping_address_id != payload.shipping_address_id
                    or (payload.total is not None and cached.total != payload.total)
                ):
                    raise _on_prem_checkout_required()
                if acceptance is not None:
                    recorded = sale_terms.find(order_id=cached.id)
                    if recorded is None or recorded.request_hash != request_hash:
                        raise HTTPException(status_code=409, detail="Order acceptance unavailable")
                    set_acceptance_version(response, recorded.version)
                if (
                    tenant_id == "default" and not integration_authorized and cached.user_id is None
                    and supplied_guest_session and idempotency.get_valid(
                        cached.id, ON_PREM_GUEST_RESULT_ENDPOINT, None, on_prem_guest_result_binding(supplied_guest_session),
                    )
                ):
                    response.headers["X-Guest-Order-Session"] = supplied_guest_session
                return cached

        t_orders, = reflected_tables(s, "orders")

        # Проверка существования заказа
        existing = s.execute(select(t_orders).where(
            t_orders.c.id == order_id, t_orders.c.tenant_id == tenant_id,
        )).mappings().one_or_none()
        if existing is not None:
            if storefront:
                hold = stock.get(order_id)
                if (
                    hold is not None
                    and hold.request_hash == request_hash
                    and (checkout_key is None or hold.checkout_key == checkout_key)
                    and existing.user_id == x_user_id
                    and (x_user_id is not None or guest_session_matches(hold, supplied_guest_session))
                ):
                    if x_user_id is None:
                        response.headers["X-Guest-Order-Session"] = supplied_guest_session
                    recorded = sale_terms.find(order_id=order_id)
                    if recorded is not None:
                        set_acceptance_version(response, recorded.version)
                    return accepted_order_response(s, existing, hold.currency, include_contacts=x_user_id is not None)
                raise HTTPException(status_code=409, detail="Order already exists")
            if not on_prem_generated and request_hash is not None and existing.user_id == x_user_id:
                recorded = sale_terms.find(order_id=order_id)
                if recorded is not None and recorded.request_hash == request_hash:
                    set_acceptance_version(response, recorded.version)
                    return accepted_order_response(s, existing)
            if replay_only:
                raise _on_prem_checkout_required()
            raise HTTPException(status_code=409, detail="Order already exists")

        if replay_only:
            raise _on_prem_checkout_required()
        if storefront and supplied_guest_session is not None and not GUEST_SESSION_PATTERN.fullmatch(supplied_guest_session):
            raise HTTPException(422, detail={"code": "guest_order_session_invalid", "message": "Invalid guest order session"})
        require_store_policy(tenant_id)
        terms = sale_terms.current()
        if storefront:
            require_sale_configuration(terms)
        if (terms is not None and terms.settings is not None and not storefront
                and integration_authorized and acceptance is None):
            terms = None
        sale_terms.validate(acceptance, terms)

        shipping_address_id = payload.shipping_address_id
        if storefront:
            # Agent checkout takes the hosting lock before locking stock as well.
            lock_hosting(s, tenant_id)
            quantities = _storefront_quantities(payload.items)
            token = payload.shipping_quote_id or ""
            neutral_quote = carrier and token.startswith(checkout_adapter_flow.QUOTE_PREFIX)
            if carrier and not neutral_quote:
                carrier_delivery = shipping_for_order(
                    s, tenant_id, terms, quantities, payload.shipping_quote_id, payload.pickup_point_code,
                    adapter_id=HISTORICAL_CARRIER, order_id=order_id,
                    recipient_name=payload.recipient_name, recipient_phone=payload.recipient_phone,
                    recipient_address=payload.recipient_address,
                )
            items, final_total, currency = _storefront_terms(s, tenant_id, payload.items, quantities)
            if neutral_quote:
                try:
                    delivery, fee, saved_address_id = checkout_adapter_flow.consume_quote(
                        s, tenant_id, terms, quantities, token, payload.pickup_point_code, order_id=order_id,
                        currency=currency, recipient=(payload.recipient_name, payload.recipient_phone, payload.recipient_address),
                        items=items, subtotal=final_total, buyer_id=int(x_user_id) if x_user_id is not None else None,
                    )
                    shipping_address_id = saved_address_id
                    carrier_delivery = delivery, fee
                except checkout_adapters.AdapterError as exc:
                    raise HTTPException(409, detail={"code": str(exc)}) from None
        else:
            validation_result = _validate_offers_and_prices(s, payload.items)
            items = validation_result["items"]
            final_total = payload.total if payload.total is not None else validation_result["total"]

        # Определяем user_id для заказа
        order_user_id = x_user_id if x_user_id else None
        shipping = None if carrier else order_shipping(s, payload, order_user_id, tenant_id)

        if storefront:
            if carrier:
                if currency != carrier_delivery[0]["currency"]:
                    raise HTTPException(422, detail={"code": "delivery_currency_mismatch"})
                shipping, delivery_fee = carrier_delivery
            else:
                shipping, delivery_fee = configured_shipping(
                    terms, payload.fulfillment_method, shipping, payload.shipping_address_id, currency,
                )
            final_total += delivery_fee
            if final_total > Decimal("9999999999.99"):
                raise HTTPException(422, detail={"code": "invalid_order_total"})

        order_result = persist_order(
            s, order_id=order_id, tenant_id=tenant_id,
            status="new" if storefront else payload.status,
            channel="web" if storefront else payload.channel or "web",
            guest_email=payload.guest_email, guest_phone=payload.guest_phone,
            shipping_address_id=shipping_address_id,
            user_id=order_user_id, final_total=final_total, items=items,
            shipping=shipping,
        )

        if storefront:
            stock.hold(
                order_id, quantities, datetime.fromisoformat(order_result.created_at) + STOCK_HOLD_TTL,
                currency=currency, request_hash=request_hash, checkout_key=checkout_key,
            )
            if order_user_id is None:
                guest_session = supplied_guest_session or secrets.token_urlsafe(32)
                stock.bind_guest_session(
                    order_id, hashlib.sha256(guest_session.encode()).hexdigest(),
                    datetime.fromisoformat(order_result.created_at) + timedelta(days=2),
                )
                response.headers["X-Guest-Order-Session"] = guest_session
            order_result.currency = currency
            order_result.items = [
                {**line, "price": float(line["price"]), "qty": float(line["qty"]), "total": float(line["total"])}
                for line in items
            ]
        elif (
            on_prem_generated and tenant_id == "default" and not integration_authorized
            and order_user_id is None and supplied_guest_session and (payload.channel or "web") == "web"
        ):
            idempotency.create(
                order_id, ON_PREM_GUEST_RESULT_ENDPOINT, None, on_prem_guest_result_binding(supplied_guest_session),
                {"id": order_id}, 200,
            )
            response.headers["X-Guest-Order-Session"] = supplied_guest_session

        if terms is not None:
            sale_terms.record(
                terms, datetime.fromisoformat(order_result.created_at),
                order_id=order_id, request_hash=request_hash,
            )
            if storefront:
                from ..services import checkout_fiscal

                checkout_fiscal.record_acceptance(s, tenant_id, order_id, terms.version, final_total, currency, shipping)
            set_acceptance_version(response, terms.version)

        if idempotency_key and not storefront:
            idempotency.create(
                idempotency_key,
                ORDER_CREATE_ENDPOINT,
                x_user_id,
                request_data,
                order_result.model_dump(exclude_unset=True),
                201,
            )

    return order_result
