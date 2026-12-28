from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import re
from secrets import token_urlsafe
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Header, HTTPException, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text

from ..db import session_scope
from ..payments.checkout_config import historic_payment, require_new_payment_dispatch, resolve_checkout_payment
from ..payments.receipts import reserve_receipt
from ..payments.schemas import NextAction, PaymentIntentCreateSchema, PaymentStatus, RefundSummary
from ..payments.service import PaymentRetryWindowExpired, PaymentService, TERMINAL_STATUSES
from ..mw.tenant import get_tenant_id, integration_access_mode
from ..services import checkout_adapter_flow as installed_flow, checkout_adapter_storage as installed_storage
from ..services import checkout_adapters as installed_wire
from ..services.hosting import lock_hosting
from ..repositories.access_tokens import AccessTokensRepository
from ..repositories.agent_checkout import AgentCheckoutRepository
from ..repositories.agent_stock import AgentStockRepository, STOCK_HOLD_TTL
from ..repositories.payments import get_refund_summary, payment_order, PaymentsRepository
from .orders_create import configured_shipping, persist_order
from .sale_terms import ORDER_ACCEPTANCE_HEADERS, SaleTermsAcceptance, SaleTermsRepository, set_acceptance_version
from ..services.saas_legal import require_sale_configuration, require_store_policy


class ErrorDetail(BaseModel):
    code: str
    message: str
    trace_id: str | None = None


class CheckoutError(BaseModel):
    error: ErrorDetail


class GrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_amount: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")

    @model_validator(mode="after")
    def require_amount_and_currency(self):
        if (self.max_amount is None) != (self.currency is None):
            raise ValueError("max_amount and currency must be supplied together")
        return self


class GrantResponse(BaseModel):
    id: str
    agent_token: str
    tenant_id: str
    expires_at: datetime


class RequestedItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offer_id: str | None = Field(default=None, min_length=1, max_length=64)
    sku: str | None = Field(default=None, min_length=1, max_length=128)
    qty: Decimal = Field(gt=0, le=999999, decimal_places=3)


class QuoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[RequestedItem] = Field(min_length=1, max_length=100)
    fulfillment_method: Literal["pickup"] = "pickup"


class QuoteConfirmation(BaseModel):
    sale_terms_acceptance: SaleTermsAcceptance | None = None


class QuoteItem(BaseModel):
    offer_id: str
    sku: str
    qty: Decimal
    unit_price: Decimal
    total: Decimal


class QuoteTerms(BaseModel):
    items: list[QuoteItem]
    fulfillment_method: Literal["pickup"] = "pickup"
    currency: str
    subtotal: Decimal
    discount: Decimal
    delivery: Decimal
    fees: Decimal
    total: Decimal


class QuoteResponse(QuoteTerms):
    id: str
    tenant_id: str
    buyer_id: int
    expires_at: datetime
    status: Literal["pending", "confirmed"]
    confirmed_at: datetime | None


router = APIRouter(
    prefix="/agent-checkout",
    tags=["agent-checkout"],
    responses={
        401: {"model": CheckoutError, "description": "Missing, expired, or invalid bearer for this operation"},
        429: {"model": CheckoutError, "description": "Rate limit exceeded"},
    },
)
buyer_bearer = HTTPBearer(
    scheme_name="buyerBearer", description="Core buyer access token. X-User-Id is ignored.",
    auto_error=False,
)
agent_bearer = HTTPBearer(
    scheme_name="agentBearer", description="Checkout grant bearer for the selected shop.",
    auto_error=False,
)
BuyerBearer = Annotated[HTTPAuthorizationCredentials | None, Security(buyer_bearer)]
AgentBearer = Annotated[HTTPAuthorizationCredentials | None, Security(agent_bearer)]
ShopHeader = Annotated[str, Header(alias="X-Tenant-Id", description="Shop identifier")]
CENT = Decimal("0.01")
GRANT_TTL = timedelta(minutes=15)
QUOTE_TTL = timedelta(minutes=5)
QUOTE_ERRORS = {
    404: {"model": CheckoutError, "description": "Quote not found within the caller's shop and ownership scope"},
    410: {"model": CheckoutError, "description": "Quote expired"},
}


def utcnow():
    return datetime.now(timezone.utc)


def fail(status, code, message):
    raise HTTPException(status, detail={"code": code, "message": message})


def require_token(credentials):
    if credentials is None:
        fail(401, "unauthorized", "Bearer token required")
    return credentials.credentials


def require_buyer(session, credentials):
    buyer = AccessTokensRepository(session).get_valid(require_token(credentials))
    if buyer is None:
        fail(401, "unauthorized", "Valid buyer access token required")
    return buyer


def require_grant(repository, credentials, *, lock=False):
    grant = repository.valid_grant(require_token(credentials), lock=lock)
    if grant is None:
        fail(401, "unauthorized", "Valid agent grant for this shop required")
    return grant


def check_grant_limit(grant, terms):
    if grant.max_amount is None:
        return
    if terms.currency != grant.currency:
        fail(422, "grant_currency_mismatch", "Quote currency differs from the grant currency")
    if terms.total > grant.max_amount:
        fail(422, "grant_limit_exceeded", "Quote total exceeds the grant limit")


def calculate(repository, items, *, lock=False):
    offer_ids = {item.offer_id for item in items if item.offer_id is not None}
    skus = {item.sku for item in items if item.offer_id is None}
    rows = repository.catalog_rows(offer_ids, skus, lock=lock)
    by_id = {row.id: row for row in rows}
    by_sku = defaultdict(list)
    for row in rows:
        by_sku[row.sku].append(row)

    quantities = defaultdict(Decimal)
    for item in items:
        if item.offer_id is None and item.sku is None:
            fail(422, "missing_item_identifier", "Each item needs an offer_id or SKU")
        if item.offer_id is not None:
            row = by_id.get(item.offer_id)
            if row is None or (item.sku is not None and item.sku != row.sku):
                fail(422, "offer_not_found", "Offer not found for the requested identifier")
        else:
            matches = by_sku[item.sku]
            if not matches:
                fail(422, "offer_not_found", "SKU not found in this shop")
            if len(matches) > 1:
                fail(422, "ambiguous_sku", "Use offer_id to select a variant for this SKU")
            row = matches[0]
        quantities[row.id] += item.qty

    currencies = set()
    lines = []
    for offer_id, qty in sorted(quantities.items()):
        row = by_id[offer_id]
        if row.qty is None or not row.qty.is_finite() or row.qty < qty:
            fail(422, "insufficient_stock", "Available stock is below the requested quantity")
        if row.amount is None or not row.amount.is_finite() or row.amount < 0:
            fail(422, "no_price", "Offer has no valid regular price")
        if not re.fullmatch(r"[A-Z]{3}", row.currency or ""):
            fail(422, "invalid_currency", "Offer has an invalid currency")
        currencies.add(row.currency)
        lines.append(QuoteItem(
            offer_id=row.id, sku=row.sku, qty=qty, unit_price=row.amount,
            total=(row.amount * qty).quantize(CENT, rounding=ROUND_HALF_UP),
        ))
    if len(currencies) != 1:
        fail(422, "currency_mismatch", "All items must have the same currency")

    subtotal = sum(line.total for line in lines)
    zero = Decimal("0.00")
    return QuoteTerms(
        items=lines, currency=currencies.pop(), subtotal=subtotal,
        discount=zero, delivery=zero, fees=zero, total=subtotal,
    )


def require_live_quote(quote, now):
    if quote is None:
        fail(404, "quote_not_found", "Quote not found")
    if quote.expires_at <= now:
        fail(410, "quote_expired", "Quote expired")


def quote_response(quote, confirmed_at=None):
    confirmed_at = confirmed_at or quote.confirmed_at
    return QuoteResponse(
        **quote.terms, id=quote.id, tenant_id=quote.tenant_id, buyer_id=quote.buyer_id,
        expires_at=quote.expires_at,
        confirmed_at=confirmed_at.astimezone(timezone.utc) if confirmed_at is not None else None,
        status="confirmed" if confirmed_at else "pending",
    )


@router.post("/grants", status_code=201, response_model=GrantResponse)
def create_grant(
    response: Response, credentials: BuyerBearer, x_tenant_id: ShopHeader = "default",
    body: GrantRequest | None = None,
):
    """Issue a shop-scoped agent credential using the buyer identity from the core token."""
    response.headers["Cache-Control"] = "no-store"
    with session_scope() as session:
        buyer = require_buyer(session, credentials)
        token = "agent_" + token_urlsafe(32)
        tenant_id = get_tenant_id()
        require_store_policy(tenant_id)
        expires_at = min(utcnow() + GRANT_TTL, buyer["expires_at"])
        grant_id = uuid4().hex
        limits = body.model_dump() if body is not None else {}
        AgentCheckoutRepository(session, tenant_id).create_grant(
            id=grant_id, token=token, buyer_id=buyer["user_id"], expires_at=expires_at, **limits,
        )
        return GrantResponse(id=grant_id, agent_token=token, tenant_id=tenant_id, expires_at=expires_at)


@router.post(
    "/grants/{grant_id}/revoke", status_code=204,
    responses={404: {"model": CheckoutError, "description": "Grant not found within buyer and shop scope"}},
)
def revoke_grant(grant_id: str, credentials: BuyerBearer, x_tenant_id: ShopHeader = "default"):
    """Revoke this buyer's grant for the selected shop."""
    with session_scope() as session:
        buyer = require_buyer(session, credentials)
        repository = AgentCheckoutRepository(session, get_tenant_id())
        if repository.revoke_grant(grant_id, buyer["user_id"]) is None:
            fail(404, "grant_not_found", "Grant not found")
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.post(
    "/quotes", status_code=201, response_model=QuoteResponse,
    responses={
        422: {"model": CheckoutError, "description": "Invalid items, unavailable offer, stock, price, or currency"},
    },
)
def create_quote(
    body: QuoteRequest, response: Response, credentials: AgentBearer,
    x_tenant_id: ShopHeader = "default",
):
    """Quote pickup using current regular prices and stock at the main warehouse.

    Amounts are decimal strings, with line totals rounded half up to two decimal places.
    """
    response.headers["Cache-Control"] = "no-store"
    with session_scope() as session:
        repository = AgentCheckoutRepository(session, get_tenant_id())
        grant = require_grant(repository, credentials, lock=True)
        require_store_policy(repository.tenant_id)
        current = SaleTermsRepository(session, repository.tenant_id).current()
        require_sale_configuration(current)
        pickup_shipping(current)
        terms = calculate(repository, body.items)
        check_grant_limit(grant, terms)
        now = utcnow()
        if grant.expires_at <= now:
            fail(401, "unauthorized", "Agent grant expired")
        quote = repository.create_quote(
            id=uuid4().hex, grant=grant, terms=terms.model_dump(mode="json"),
            expires_at=min(now + QUOTE_TTL, grant.expires_at),
        )
        return quote_response(quote)


@router.get("/quotes/{quote_id}", response_model=QuoteResponse, responses=QUOTE_ERRORS)
def get_quote(
    quote_id: str, response: Response, buyer_credentials: BuyerBearer, agent_credentials: AgentBearer,
    x_tenant_id: ShopHeader = "default",
):
    """Read a quote as its buyer or with the specific agent grant that created it."""
    response.headers["Cache-Control"] = "no-store"
    with session_scope() as session:
        repository = AgentCheckoutRepository(session, get_tenant_id())
        quote = find_readable_quote(repository, quote_id, buyer_credentials, agent_credentials)
        require_live_quote(quote, utcnow())
        if quote.confirmed_at is not None:
            recorded = SaleTermsRepository(session, quote.tenant_id).find(quote_id=quote.id)
            if recorded is not None:
                set_acceptance_version(response, recorded.version)
        return quote_response(quote)


@router.post(
    "/quotes/{quote_id}/confirm", response_model=QuoteResponse,
    responses={
        **QUOTE_ERRORS,
        409: {"model": CheckoutError, "description": "Catalog terms changed, or price or stock is unavailable"},
    },
)
def confirm_quote(
    quote_id: str, response: Response, credentials: BuyerBearer,
    x_tenant_id: ShopHeader = "default", payload: QuoteConfirmation | None = None,
):
    """Confirm this buyer's stored terms after rechecking current price and stock.

    If the terms changed, the buyer needs a new quote.
    """
    response.headers["Cache-Control"] = "no-store"
    with session_scope() as session:
        buyer = require_buyer(session, credentials)
        repository = AgentCheckoutRepository(session, get_tenant_id())
        quote = repository.find_quote(quote_id, buyer["user_id"], lock=True)
        require_live_quote(quote, utcnow())
        check_current_terms(repository, quote)
        sale_terms = SaleTermsRepository(session, quote.tenant_id)
        acceptance = payload.sale_terms_acceptance if payload else None
        recorded = sale_terms.find(quote_id=quote.id)
        current = sale_terms.current()
        if quote.confirmed_at is None:
            require_store_policy(quote.tenant_id)
            require_sale_configuration(current)
        check_pickup_version(current, recorded)
        terms = recorded if recorded is not None else current
        sale_terms.validate(acceptance, terms)
        now = utcnow()
        require_live_quote(quote, now)
        if buyer["expires_at"] <= now:
            fail(401, "unauthorized", "Buyer access token expired")
        if recorded is None and terms is not None:
            sale_terms.record(terms, now, quote_id=quote.id)
        if quote.confirmed_at is None:
            repository.confirm_quote(quote.id, now)
        if terms is not None:
            set_acceptance_version(response, terms.version)
        return quote_response(quote, quote.confirmed_at or now)


def find_readable_quote(repository, quote_id, buyer_credentials, agent_credentials, *, lock=False):
    token = require_token(buyer_credentials or agent_credentials)
    if token.startswith("agent_"):
        grant = require_grant(repository, agent_credentials)
        return repository.find_quote(quote_id, grant.buyer_id, grant_id=grant.id, lock=lock)
    buyer = require_buyer(repository.session, buyer_credentials)
    return repository.find_quote(quote_id, buyer["user_id"], lock=lock)


def check_current_terms(repository, quote, *, lock=False):
    original = QuoteTerms.model_validate(quote.terms)
    try:
        current = calculate(repository, original.items, lock=lock)
    except HTTPException as exc:
        if exc.status_code != 422:
            raise
        fail(409, "quote_changed", "Quoted items, price, or stock are no longer available")
    if current != original:
        fail(409, "quote_changed", "Quoted terms changed")
    return original


class PurchaseResponse(BaseModel):
    order_id: str
    payment_id: str
    payment_status: PaymentStatus
    next_action: NextAction | None
    refund_summary: RefundSummary | None = None


class PurchaseReadResponse(PurchaseResponse):
    pickup_address: str | None = None


PURCHASE_PATH = "/quotes/{quote_id}/purchase"


def purchase_response(quote, payments, hold):
    row = payments.get_by_id(quote.payment_id)
    action = row.get("next_action") if row and row["status"] not in TERMINAL_STATUSES else None
    status = "cancelled" if hold and hold.state == "expired" else "pending"
    return PurchaseResponse(
        order_id=quote.order_id,
        payment_id=quote.payment_id,
        payment_status=row["status"] if row else status,
        next_action=NextAction.model_validate(action) if action else None,
        refund_summary=get_refund_summary(
            payments.session, tenant_id=quote.tenant_id, order_id=quote.order_id,
            payment_id=row["id"] if row else None,
        ),
    )


def pickup_shipping(terms):
    if terms is None or terms.settings is None:
        return None
    shipping, _ = configured_shipping(terms, "pickup", None, None, None)
    return shipping


def check_pickup_version(current, recorded):
    if current is not None and current.settings is not None:
        if recorded is not None and current.version != recorded.version:
            fail(409, "sale_terms_acceptance_required", "The shop's sale terms changed. Request a new quote.")
        return pickup_shipping(current)
    return None


@router.post(
    PURCHASE_PATH, response_model=PurchaseResponse,
    responses={
        **QUOTE_ERRORS,
        409: {"model": CheckoutError, "description": "Quote is unconfirmed or no longer matches the catalog"},
        422: {"model": CheckoutError, "description": "Missing idempotency key or invalid payment amount"},
        503: {"model": CheckoutError, "description": "Payment provider unavailable"},
    },
)
def purchase_quote(
    quote_id: str, response: Response, credentials: AgentBearer,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)],
    x_tenant_id: ShopHeader = "default",
):
    """Buy a confirmed quote once. All keys for a quote resolve to the same purchase."""
    response.headers["Cache-Control"] = "no-store"
    if not idempotency_key.strip():
        fail(422, "invalid_idempotency_key", "Idempotency-Key must not be blank")

    tenant_id = get_tenant_id()
    neutral_start = False
    with session_scope() as session:
        repository = AgentCheckoutRepository(session, tenant_id)
        grant = require_grant(repository, credentials, lock=True)
        quote = repository.find_quote(quote_id, grant.buyer_id, grant_id=grant.id, lock=True)
        if quote is None:
            fail(404, "quote_not_found", "Quote not found")
        if grant.expires_at <= utcnow():
            fail(401, "unauthorized", "Agent grant expired")
        if quote.order_id is None:
            require_store_policy(tenant_id)
            require_live_quote(quote, utcnow())
            if quote.confirmed_at is None:
                fail(409, "quote_unconfirmed", "Buyer confirmation required")
            sale_terms = SaleTermsRepository(session, tenant_id)
            accepted = sale_terms.find(quote_id=quote.id)
            current = sale_terms.current()
            require_sale_configuration(current)
            shipping = check_pickup_version(current, accepted)
            if accepted is None:
                sale_terms.validate(None, current)
            if integration_access_mode() == "saas":
                lock_hosting(session, tenant_id)
            terms = check_current_terms(repository, quote, lock=True)
            check_grant_limit(grant, terms)
            require_live_quote(quote, utcnow())
            if not Decimal("0") < terms.total <= Decimal("9999999999.99"):
                fail(422, "invalid_payment_amount", "Quote total is outside the supported payment range")
            try:
                chosen = installed_wire.agent_choice(tenant_id, terms.currency)
                config = None if chosen is not None else resolve_checkout_payment(
                    tenant_id, currency=terms.currency, session=session, quote_id=quote.id,
                )
            except ValueError as exc:
                if str(exc) == "invalid_payment_currency":
                    fail(422, "invalid_payment_currency", "The configured checkout does not support this currency")
                fail(503, "payment_provider_unavailable", "No agent checkout provider available")
            reserved_at = utcnow()
            require_live_quote(quote, reserved_at)
            if grant.expires_at <= reserved_at:
                fail(401, "unauthorized", "Agent grant expired")

            order_id = f"order-{uuid4().hex}"
            payment_id = f"pi_{uuid4().hex}"
            persist_order(
                session, order_id=order_id, tenant_id=tenant_id, channel="agent",
                user_id=str(quote.buyer_id), final_total=terms.total, shipping=shipping,
                items=[{
                    "offer_id": item.offer_id, "qty": item.qty,
                    "price": item.unit_price, "total": item.total,
                } for item in terms.items],
            )
            if shipping is not None:
                sale_terms.record(accepted, accepted.accepted_at, order_id=order_id)
                if chosen is not None:
                    from ..services import checkout_fiscal

                    checkout_fiscal.record_acceptance(
                        session, tenant_id, order_id, accepted.version, terms.total, terms.currency, shipping,
                    )
            stock = AgentStockRepository(session, tenant_id)
            stock.hold(
                order_id, {item.offer_id: item.qty for item in terms.items}, reserved_at + STOCK_HOLD_TTL,
                currency=terms.currency if chosen is not None else None,
            )
            if chosen is not None:
                try:
                    row, neutral_start = installed_flow.prepare_payment(
                        session, tenant_id, payment_order(session, order_id), stock.get(order_id),
                        chosen.profile_id, chosen.profile_version, chosen.method_id, None, quote_id=quote.id,
                    )
                except installed_wire.AdapterError:
                    fail(503, "payment_provider_unavailable", "No agent checkout provider available")
                payment_id = str(row["id"])
                provider = installed_wire.PAYMENT_MARKER
                shop_id = secret_ref = None
                return_url = row["request"]["return_url"]
            else:
                try:
                    reserve_receipt(
                        session, config.receipt, tenant_id=tenant_id, order_id=order_id,
                        payment_id=payment_id, total=terms.total, currency=terms.currency,
                        record_disabled=historic_payment(config.provider), provider=config.provider,
                    )
                except ValueError:
                    fail(503, "payment_provider_unavailable", "No agent checkout provider available")
                provider, shop_id, return_url, secret_ref = config.provider, config.shop_id, config.return_url, config.secret_ref
            repository.reserve_purchase(
                quote.id, order_id=order_id, payment_id=payment_id,
                provider=provider, shop_id=shop_id, return_url=return_url,
                secret_ref=secret_ref, reserved_at=reserved_at,
            )
            quote = repository.find_quote(quote_id, grant.buyer_id, grant_id=grant.id)
        buyer_id, grant_id = grant.buyer_id, grant.id
        mark_dispatch = historic_payment(quote.payment_provider)
        order_id = quote.order_id

    if quote.payment_provider == installed_wire.PAYMENT_MARKER:
        with session_scope() as session:
            repository = AgentCheckoutRepository(session, tenant_id)
            require_grant(repository, credentials, lock=True)
            row = installed_storage.operation(session, tenant_id, "payment", order_id)
            if row is None or str(row["id"]) != quote.payment_id:
                fail(503, "payment_provider_unavailable", "No agent checkout provider available")
            try:
                installed_flow.dispatch(row, neutral_start or (row["result"] or {}).get("dispatch_state") == "queued")
            except installed_wire.AdapterError:
                fail(503, "payment_provider_unavailable", "No agent checkout provider available")
        with session_scope() as session:
            stock = AgentStockRepository(session, tenant_id)
            return purchase_response(quote, PaymentsRepository(session), stock.get(order_id))

    # Persist the possibility of a remote charge before sending any request.
    if mark_dispatch:
        with session_scope() as session:
            repository = AgentCheckoutRepository(session, tenant_id)
            require_grant(repository, credentials, lock=True)
            reserved = repository.find_quote(quote_id, buyer_id, grant_id=grant_id, lock=True)
            stock = AgentStockRepository(session, tenant_id)
            hold = stock.get(order_id)
            if hold is not None and not hold.dispatch_started and hold.state == "held" and not hold.due:
                try:
                    require_new_payment_dispatch(session, reserved)
                except ValueError:
                    fail(503, "payment_provider_unavailable", "No agent checkout provider available")
                stock.mark_dispatch(order_id)

    # Commit the order and provider idempotency identifier before dispatch.
    # Lock the grant again across dispatch so revocation can win between transactions.
    with session_scope() as session:
        repository = AgentCheckoutRepository(session, tenant_id)
        grant = require_grant(repository, credentials, lock=True)
        quote = repository.find_quote(quote_id, buyer_id, grant_id=grant_id, lock=True)
        payments = PaymentService(session)
        stock = AgentStockRepository(session, tenant_id)
        hold = stock.get(quote.order_id)
        if hold and (hold.due or hold.state != "held"):
            payments.expire_agent_stock(quote, hold)
            return purchase_response(quote, payments.repo, stock.get(quote.order_id))
        if payments.repo.get_by_id(quote.payment_id) is None:
            terms = QuoteTerms.model_validate(quote.terms)
            check_grant_limit(grant, terms)
            try:
                payments.create_intent(
                    PaymentIntentCreateSchema(
                        order_id=quote.order_id, amount=terms.total, currency=terms.currency,
                    ),
                    provider=quote.payment_provider or "dev", payment_id=quote.payment_id,
                )
            except PaymentRetryWindowExpired:
                fail(503, "payment_retry_window_expired", "Payment requires reconciliation")
            except ValueError:
                fail(503, "payment_provider_unavailable", "No agent checkout provider available")
        return purchase_response(quote, payments.repo, hold)


@router.get(
    PURCHASE_PATH, response_model=PurchaseReadResponse, response_model_exclude_unset=True,
    responses={
        200: {"headers": {
            "X-Sale-Terms-Version": {**ORDER_ACCEPTANCE_HEADERS["X-Sale-Terms-Version"], "required": False},
            "Cache-Control": {"required": True, "schema": {"type": "string", "enum": ["no-store"]}},
        }},
        404: {"model": CheckoutError, "description": "Purchase not found within caller scope"},
    },
)
def get_purchase(
    quote_id: str, response: Response, buyer_credentials: BuyerBearer, agent_credentials: AgentBearer,
    x_tenant_id: ShopHeader = "default",
) -> PurchaseReadResponse:
    """Read the recorded order and current provider payment state."""
    response.headers["Cache-Control"] = "no-store"
    if installed_wire.enabled():
        with session_scope() as session:
            tenant = get_tenant_id()
            repository = AgentCheckoutRepository(session, tenant)
            accessible = find_readable_quote(repository, quote_id, buyer_credentials, agent_credentials, lock=False)
            recorded_operation = (installed_storage.operation(session, tenant, "payment", accessible.order_id)
                                  if accessible and accessible.order_id
                                  and accessible.payment_provider == installed_wire.PAYMENT_MARKER else None)
        if recorded_operation is not None:
            try:
                installed_flow.dispatch(recorded_operation)
            except installed_wire.AdapterError:
                pass  # The response below still shows the locally recorded state.
    with session_scope() as session:
        repository = AgentCheckoutRepository(session, get_tenant_id())
        quote = find_readable_quote(repository, quote_id, buyer_credentials, agent_credentials, lock=True)
        if quote is None or quote.order_id is None:
            fail(404, "purchase_not_found", "Purchase not found")
        stock = AgentStockRepository(session, quote.tenant_id)
        hold = stock.get(quote.order_id)
        payments = PaymentService(session)
        if hold and hold.due:
            payments.expire_agent_stock(quote, hold)
        elif historic_payment(quote.payment_provider):
            payments.refresh_checkout_payment(quote)
        recorded = SaleTermsRepository(session, quote.tenant_id).find(order_id=quote.order_id)
        if recorded is not None:
            set_acceptance_version(response, recorded.version)
        pickup = session.scalar(text("""
            SELECT shipping #>> '{address,display}' FROM order_deliveries
            WHERE tenant_id=:tenant_id AND order_id=:order_id AND shipping_address_id IS NULL
              AND shipping->>'method'='pickup'
              AND jsonb_typeof(shipping #> '{address,display}')='string'
        """), {"tenant_id": quote.tenant_id, "order_id": quote.order_id})
        purchase = purchase_response(quote, payments.repo, stock.get(quote.order_id)).model_dump()
        if pickup and pickup.strip():
            purchase["pickup_address"] = pickup
        return PurchaseReadResponse.model_validate(purchase)
