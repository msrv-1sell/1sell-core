"""Opt-in internal checkout contract for installed payment and shipping adapters."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import Field, SecretStr, StrictBool, StrictInt
from sqlalchemy import func, insert, select, text

from ..db import session_scope
from ..mw.tenant import integration_access_mode, storefront_tenant
from ..repositories.agent_checkout import AgentCheckoutRepository
from ..repositories.agent_stock import AgentStockRepository
from ..repositories.payments import managed_carrier_order
from ..services import checkout_adapter_refunds as refunds
from ..services import checkout_shipment_actions as shipment_actions
from ..services import checkout_adapter_flow as flow, checkout_adapter_storage as storage, checkout_adapters as wire, checkout_logistics as logistics
from ..services.checkout_common import claim_quote_attempt
from ..services import checkout_merchant_address as merchant_address
from ..services import checkout_fiscal as fiscal
from ..services.saas_legal import require_sale_configuration, require_store_policy
from .agent_checkout import BuyerBearer, require_buyer
from .sale_terms import SaleTermsRepository, configured_sale_settings, set_acceptance_version
from .seller_memberships import SellerUser, TenantId
from .seller_operations import seller_session
from .storefront_order_payment import GuestSession, _owned_order

seller = APIRouter(prefix="/internal/v1/seller/shops/{tenant_id}/checkout-adapters", include_in_schema=False)
storefront = APIRouter(prefix="/internal/v1/storefront/checkout-adapters", include_in_schema=False)


class Settings(wire.Wire):
    expected_version: UUID | None
    kind: wire.Kind
    adapter_id: wire.ID
    adapter_version: wire.Version
    country: wire.Country
    currency: wire.Currency
    settings: dict[wire.ID, str | StrictInt | StrictBool] = Field(max_length=32)
    secrets: dict[wire.ID, SecretStr] = Field(max_length=32, repr=False)


class Expected(wire.Wire):
    expected_version: UUID


class Choice(wire.Wire):
    profile_id: UUID
    profile_version: UUID
    method_id: wire.ID


class PaymentChoice(Choice):
    expected_money: wire.ClientMoney | None = None


class ShipmentGroup(wire.Wire):
    parcel_ids: list[wire.ID] = Field(min_length=1, max_length=100)


class Item(wire.Wire):
    offer_id: Annotated[str, Field(min_length=1, max_length=64)]
    qty: Annotated[StrictInt, Field(ge=1, le=100)]


class SavedAddressSelection(wire.Wire):
    address_id: Annotated[StrictInt, Field(ge=1, le=9_223_372_036_854_775_807)]


class QuoteRequest(Choice):
    items: list[Item] = Field(min_length=1, max_length=100)
    destination: Annotated[str, Field(min_length=1, max_length=255)] | logistics.Destination | SavedAddressSelection


def require_enabled():
    if not wire.enabled() or integration_access_mode() != "saas":
        raise HTTPException(404, detail={"code": "checkout_adapters_unavailable"})


def error(exc):
    code = str(exc)
    if code == "shipping_merchant_authentication_required":
        status = 401
    elif code.endswith("_not_found"):
        status = 404
    elif code.endswith("_forbidden"):
        status = 403
    elif code.endswith("_unavailable"):
        status = 503
    elif code.endswith("_conflict") or code.endswith("_changed"):
        status = 409
    else:
        status = 422
    return HTTPException(status, detail={"code": code}, headers={"Cache-Control": "private, no-store"})


def tenant_for_request(request):
    require_enabled()
    tenant = storefront_tenant(request)
    if tenant is None:
        raise HTTPException(404, detail={"code": "storefront_not_found"})
    return tenant


def profile_view(profile):
    values = storage.profile_view(profile)
    if profile["kind"] == "payment":
        try:
            adapter, manifest = wire.installed("payment", profile["adapter_id"], profile["adapter_version"])
            policy = fiscal.policy(adapter, manifest, profile["settings"])
        except wire.AdapterError:
            policy = None
        if policy is not None:
            values["fiscal_policy"] = policy
    return values


@seller.get("")
def list_profiles(tenant_id: TenantId, user_id: SellerUser):
    require_enabled()
    with seller_session(tenant_id, user_id, "integrations.manage") as session:
        manifests = wire.manifests(tenant_id)
        return {
            "contract": wire.CONTRACT, "adapters": manifests,
            "profiles": [profile_view(row) for row in storage.profiles(session, tenant_id)],
            "currency_scales": wire.settings_currency_scales(manifests),
        }


def draft(tenant, identity, data):
    if not wire.allowed(tenant, data.kind, data.adapter_id):
        raise wire.AdapterError("checkout_adapter_profile_forbidden")
    adapter, manifest = wire.installed(data.kind, data.adapter_id, data.adapter_version)
    wire.scale(data.currency)
    if data.country not in manifest.countries or data.currency not in manifest.currencies:
        raise wire.AdapterError("checkout_adapter_region_mismatch")
    secrets = {key: value.get_secret_value() for key, value in data.secrets.items()}
    wire.check_fields(manifest, data.settings, secrets)
    policy = fiscal.policy(adapter, manifest, data.settings)
    if policy is not None and policy["mode"] != "off" and not fiscal.enabled():
        raise wire.AdapterError("checkout_fiscal_unavailable")
    context = {"tenant_id": tenant, "profile_id": str(identity), "profile_version": str(data.expected_version) if data.expected_version else None,
               "country": data.country, "currency": data.currency, "settings": data.settings, "secrets": secrets}
    try:
        result = adapter.check(context)
    except Exception:
        result = "unavailable"
    if result not in ("verified", "format_only", "rejected", "unavailable"):
        result = "unavailable"
    return secrets, result, policy


def expected_profile(session, tenant, identity, expected):
    current = storage.profiles(session, tenant, identity)
    if (current["version"] if current is not None else None) != expected:
        raise wire.AdapterError("checkout_adapter_profile_conflict")
    return current


@seller.post("/{profile_id}/check")
def check_profile(tenant_id: TenantId, user_id: SellerUser, profile_id: UUID, data: Settings):
    require_enabled()
    try:
        with seller_session(tenant_id, user_id, "integrations.manage") as session:
            expected_profile(session, tenant_id, profile_id, data.expected_version)
        _, result, policy = draft(tenant_id, profile_id, data)
        return {"status": result, **({"fiscal_policy": policy} if policy is not None else {})}
    except wire.AdapterError as exc:
        raise error(exc) from None


@seller.put("/{profile_id}")
def put_profile(tenant_id: TenantId, user_id: SellerUser, profile_id: UUID, data: Settings):
    require_enabled()
    try:
        with seller_session(tenant_id, user_id, "integrations.manage") as session:
            expected_profile(session, tenant_id, profile_id, data.expected_version)
            require_store_policy(tenant_id)
        secrets, result, policy = draft(tenant_id, profile_id, data)
        if result not in {"verified", "format_only"}:
            raise wire.AdapterError("checkout_adapter_check_" + result)
        with seller_session(tenant_id, user_id, "integrations.manage", write=True) as session:
            storage.lock(session, tenant_id, profile_id)
            existing = expected_profile(session, tenant_id, profile_id, data.expected_version)
            if existing and (existing["kind"], existing["adapter_id"]) != (data.kind, data.adapter_id):
                raise wire.AdapterError("checkout_adapter_profile_conflict")
            require_store_policy(tenant_id)
            values = data.model_dump(exclude={"expected_version", "secrets"})
            row = storage.save(session, {**values, "tenant_id": tenant_id, "profile_id": profile_id,
                                         "disabled": False, "actor_id": user_id}, secrets)
            return {**storage.profile_view(row), **({"fiscal_policy": policy} if policy is not None else {})}
    except wire.AdapterError as exc:
        raise error(exc) from None


@seller.post("/{profile_id}/disable")
def disable_profile(tenant_id: TenantId, user_id: SellerUser, profile_id: UUID, data: Expected):
    require_enabled()
    try:
        with seller_session(tenant_id, user_id, "integrations.manage", write=True) as session:
            storage.lock(session, tenant_id, profile_id)
            row = expected_profile(session, tenant_id, profile_id, data.expected_version)
            if row["disabled"]:
                return storage.profile_view(row)
            values = storage.profile_view(row)
            values.pop("version")
            result = storage.save(session, {**values, "tenant_id": tenant_id, "disabled": True, "actor_id": user_id}, {})
            return storage.profile_view(result)
    except wire.AdapterError as exc:
        raise error(exc) from None


@storefront.get("")
def choices(request: Request, credentials: BuyerBearer):
    tenant = tenant_for_request(request)
    require_store_policy(tenant)
    with session_scope(tenant_id=tenant) as session:
        require_sale_configuration(SaleTermsRepository(session, tenant).current(lock=False))
        result = []
        merchant_available = None
        for profile in storage.profiles(session, tenant):
            try:
                _, adapter, manifest = storage.current(session, tenant, profile["profile_id"], profile["kind"])
                policy = fiscal.policy(adapter, manifest, profile["settings"])
                if policy is not None and policy["mode"] != "off" and not fiscal.enabled():
                    continue
                storage.context(profile)
            except wire.AdapterError:
                continue
            merchant = wire.MERCHANT_QUOTE in manifest.capabilities
            if merchant:
                if merchant_available is None:
                    try:
                        buyer = (require_buyer(session, credentials)
                                 if len(request.headers.getlist("Authorization")) == 1 else None)
                    except HTTPException:
                        buyer = None
                    merchant_available = buyer is not None and merchant_address.confirmed_buyer(session, buyer["user_id"])
                if not merchant_available:
                    continue
            result.append({"profile_id": profile["profile_id"], "kind": profile["kind"], "title": manifest.title,
                           "methods": manifest.methods, "country": profile["country"], "currency": profile["currency"],
                           "mode": manifest.mode, "profile_version": profile["version"],
                           **({"address_source": "saved_account"} if merchant else {})})
        return {"contract": wire.CONTRACT, "choices": result}


@storefront.post("/shipping/quotes")
def estimate(request: Request, data: QuoteRequest, credentials: BuyerBearer):
    tenant = tenant_for_request(request)
    require_store_policy(tenant)
    cart = {}
    for item in data.items:
        cart[item.offer_id] = cart.get(item.offer_id, 0) + item.qty
    try:
        if sum(cart.values()) > 100:
            raise wire.AdapterError("shipping_request_invalid")
        saved = None
        with session_scope(tenant_id=tenant) as session:
            profile, adapter, manifest = storage.current(session, tenant, data.profile_id, "shipping", data.method_id)
            if profile["version"] != data.profile_version:
                raise wire.AdapterError("checkout_adapter_profile_changed")
            merchant = wire.MERCHANT_QUOTE in manifest.capabilities
            if merchant:
                if not isinstance(data.destination, SavedAddressSelection):
                    raise wire.AdapterError("shipping_merchant_saved_address_required")
                if len(request.headers.getlist("Authorization")) != 1:
                    raise wire.AdapterError("shipping_merchant_authentication_required")
                buyer = require_buyer(session, credentials)
                saved = merchant_address.read_for_quote(
                    session, tenant, buyer["user_id"], data.destination.address_id,
                )
                address = saved.display
            else:
                if isinstance(data.destination, SavedAddressSelection):
                    raise wire.AdapterError("shipping_request_invalid")
                address = data.destination if isinstance(data.destination, str) else data.destination.address
                if not address.isprintable() or (
                    isinstance(data.destination, logistics.Destination) and not data.destination.locality.isprintable()
                ):
                    raise wire.AdapterError("shipping_request_invalid")
            context = storage.context(profile)
            terms = SaleTermsRepository(session, tenant).current(lock=False)
            if configured_sale_settings(terms) is None:
                raise wire.AdapterError("shipping_sale_terms_unavailable")
            rows = {row.id: row for row in AgentCheckoutRepository(session, tenant).catalog_rows(cart.keys(), [])}
            if any(key not in rows or rows[key].currency != profile["currency"] or rows[key].amount is None
                   or not rows[key].amount.is_finite() or rows[key].amount < 0 or rows[key].qty is None
                   or not rows[key].qty.is_finite() or rows[key].qty < qty for key, qty in cart.items()):
                raise wire.AdapterError("shipping_item_unavailable")
            planned = {"parcels": []} if merchant else logistics.plan(session, tenant, cart)
            price_lines = [{"offer_id":key,"price":rows[key].amount} for key in cart]
            subtotal = sum((rows[key].amount * qty for key, qty in cart.items()), Decimal(0))
            delivery_mode = next(option.delivery_mode for option in manifest.methods if option.id == data.method_id)
            claim_quote_attempt(session, tenant)
        places = wire.scale(profile["currency"])
        adapted = None
        if saved is not None:
            adapter_request = {
                "method_id": data.method_id, "destination": saved.destination(),
                "subtotal_money": wire.money_view(profile["currency"], wire.minor_amount(subtotal, places)),
            }
        elif "shipping.parcels" in manifest.capabilities:
            adapted = logistics.adapter_dispatch(planned, data.destination)
            adapter_request = {"method_id": data.method_id, "currency": profile["currency"], "dispatch": adapted}
        else:
            adapter_request = {"cart": cart, "method_id": data.method_id, "destination": address,
                               "origin": planned["origin"], "warehouse_id": planned["warehouse_id"],
                               "parcels": planned["parcels"]}
        try:
            raw = adapter.quote_shipping(context, adapter_request)
        except Exception as exc:
            code = ("shipping_destination_out_of_zone" if saved is not None and
                    isinstance(exc, ValueError) and str(exc) == "shipping_destination_out_of_zone" else
                    "shipping_quote_unavailable")
            raise wire.AdapterError(code) from None
        try:
            quote, masses = wire.shipping_quote(raw, capabilities=manifest.capabilities, currency=profile["currency"],
                                                places=places, parcels=planned["parcels"])
        except (ValueError, KeyError, TypeError):
            raise wire.AdapterError("shipping_quote_invalid_result") from None
        delivery_mode = delivery_mode or ("pickup_point" if quote.points else "door")
        now = datetime.now(timezone.utc)
        if (quote.min_days > quote.max_days or bool(quote.points) != (delivery_mode == "pickup_point")
                or set(quote.volumetric_g) - {parcel["id"] for parcel in planned["parcels"]}):
            raise wire.AdapterError("shipping_quote_invalid_result")
        wire.money(quote.amount, wire.scale(profile["currency"]))
        if quote.currency != profile["currency"] or quote.expires_at <= now or len({point.id for point in quote.points}) != len(quote.points):
            raise wire.AdapterError("shipping_quote_invalid_result")
        try:
            shipping_minor = wire.minor_amount(quote.amount, places)
            pricing = flow.priced_cart(price_lines, subtotal, quote.currency, places, shipping_minor)
            total_money = wire.client_money(quote.currency, pricing["total_minor_units"], places)
        except (ValueError, ArithmeticError):
            raise wire.AdapterError("shipping_quote_total_invalid") from None
        identity = uuid4()
        expires = min(quote.expires_at, now + timedelta(minutes=10))
        with session_scope(tenant_id=tenant) as session:
            active_terms = SaleTermsRepository(session, tenant).current()
            storage.lock(session, tenant, data.profile_id)
            active, _, _ = storage.current(session, tenant, data.profile_id, "shipping", data.method_id)
            if (active_terms is None or active_terms.version != terms.version or active["version"] != profile["version"]
                    or (saved is None and logistics.plan(session, tenant, cart, locked=True) != planned)
                    or expires <= session.scalar(select(func.clock_timestamp()))):
                raise wire.AdapterError("checkout_adapter_profile_changed")
            if saved is not None:
                buyer = require_buyer(session, credentials)
                merchant_address.verify_quote_address(session, tenant, buyer["user_id"], saved.binding())
            destination_snapshot = ({"merchant_address": saved.binding()} if saved is not None else
                                    {"destination": address, "logistics": planned})
            session.execute(insert(storage.table(session, storage.QUOTE)).values(id=identity, tenant_id=tenant,
                            profile_id=data.profile_id, profile_version=profile["version"], method_id=data.method_id,
                            terms_version=terms.version, cart=cart, expires_at=expires,
                            snapshot={**quote.model_dump(mode="json"), **destination_snapshot, "dispatch": adapted, "masses": masses,
                                      "currency_scale": places, "delivery_mode": delivery_mode, "pricing": pricing}))
        return {"quote_id": flow.QUOTE_PREFIX + str(identity), "expires_at": expires,
                "profile_id": data.profile_id, "profile_version": data.profile_version, "method_id": data.method_id,
                "amount": quote.amount, "currency": quote.currency, "points": quote.points, "min_days":quote.min_days,
                "money": wire.client_money(quote.currency, shipping_minor, places),
                "subtotal_money": wire.client_money(quote.currency, pricing["subtotal_minor_units"], places),
                "total_money": total_money,
                "eta": {"min_days": quote.min_days, "max_days": quote.max_days}, "masses": masses,
                "max_days":quote.max_days,"parcels":[{**parcel, "volumetric_weight_g":quote.volumetric_g.get(parcel["id"])}
                                                    for parcel in planned["parcels"]], "delivery_mode":delivery_mode}
    except wire.AdapterError as exc:
        raise error(exc) from None


def owned_payment(session, tenant, order_id, request, credentials, guest_session, *, lock=False):
    if any(len(request.headers.getlist(name)) > 1 for name in ("Authorization", "X-Guest-Order-Session")):
        raise HTTPException(401, detail={"code": "unauthorized"})
    return _owned_order(session, AgentStockRepository(session, tenant), order_id, request,
                        credentials, guest_session, lock=lock)


def has_historical_payment(session, hold):
    if (hold.payment_id is None or hold.payment_provider is None or hold.payment_reserved_at is None
            or managed_carrier_order(session, hold.tenant_id, hold.order_id)):
        return False

    payments = storage.table(session, "payments")
    row = session.execute(select(payments.c.metadata).where(
        payments.c.id == hold.payment_id, payments.c.tenant_id == hold.tenant_id,
        payments.c.order_id == hold.order_id, payments.c.provider == hold.payment_provider,
        payments.c.currency == hold.currency, payments.c.amount == hold.payment_amount,
    )).one_or_none()
    return row is not None and isinstance(row.metadata, dict) and wire.PAYMENT_MARKER not in row.metadata


def order_money(order, hold, recorded):
    places = recorded["request"].get("currency_scale") if recorded else None
    if places is None:
        places = wire.scale(hold.currency)
    return wire.client_money(hold.currency, wire.minor_amount(order["total"], places), places)


def accepted_order_headers(session, tenant, order_id, response):
    response.headers["Cache-Control"] = "private, no-store"
    accepted = SaleTermsRepository(session, tenant).find(order_id=order_id)
    if accepted is not None:
        set_acceptance_version(response, accepted.version)


@storefront.get("/orders/{order_id}/summary")
def order_summary(order_id: str, request: Request, response: Response, credentials: BuyerBearer,
                  guest_session: GuestSession = None):
    tenant = tenant_for_request(request)
    with session_scope(tenant_id=tenant) as session:
        order, hold = owned_payment(session, tenant, order_id, request, credentials, guest_session)
        recorded = storage.operation(session, tenant, "payment", order_id)
        if recorded is None and has_historical_payment(session, hold):
            raise HTTPException(404, detail={"code": "checkout_adapter_historical_payment"},
                                headers={"Cache-Control": "no-store"})
        try:
            money = order_money(order, hold, recorded)
        except (ValueError, ArithmeticError):
            raise error(wire.AdapterError("checkout_adapter_currency_scale_unavailable")) from None
        accepted_order_headers(session, tenant, order_id, response)
        return {"order_id":order_id, "status":order["status"], "reservation_state":hold.state,
                "money":money, "can_start_payment":hold.state == "held" and not hold.due
                and order["status"] == "new" and hold.payment_id is None and money["minor_units"] > 0}


@storefront.get("/orders/{order_id}/payment")
def payment_status(order_id: str, request: Request, response: Response, credentials: BuyerBearer,
                   guest_session: GuestSession = None):
    tenant = tenant_for_request(request)
    with session_scope(tenant_id=tenant) as session:
        order, hold = owned_payment(session, tenant, order_id, request, credentials, guest_session)
        row = storage.operation(session, tenant, "payment", order_id)
        if row is None:
            raise error(wire.AdapterError("checkout_adapter_operation_not_found"))
        accepted_order_headers(session, tenant, order_id, response)
        result = flow.public_operation(row, refunds.receipt_status(session, tenant, "payment", row["id"]),
                                       show_redirect=order["status"] == "new" and flow.payment_hold_live(hold, row["id"]))
        return {**result, **refunds.buyer_projection(session, tenant, row)}


def require_fiscal():
    require_enabled()
    if not fiscal.enabled():
        raise error(wire.AdapterError("checkout_fiscal_not_found"))


@storefront.get("/orders/{order_id}/fiscal-documents")
def buyer_fiscal_documents(order_id: str, request: Request, response: Response, credentials: BuyerBearer,
                           guest_session: GuestSession = None):
    require_fiscal()
    tenant = tenant_for_request(request)
    with session_scope(tenant_id=tenant) as session:
        if request.headers.get("Authorization") is None:
            owned_payment(session, tenant, order_id, request, credentials, guest_session)
        else:
            if any(len(request.headers.getlist(name)) > 1 for name in ("Authorization", "X-Guest-Order-Session")):
                raise HTTPException(401, detail={"code": "unauthorized"})
            buyer = require_buyer(session, credentials)
            orders = storage.table(session, "orders")
            if session.scalar(select(orders.c.id).where(
                orders.c.tenant_id == tenant, orders.c.id == order_id,
                orders.c.user_id == str(buyer["user_id"]), orders.c.channel.in_(("web", "agent")),
            )) is None:
                raise error(wire.AdapterError("checkout_fiscal_not_found"))
        accepted_order_headers(session, tenant, order_id, response)
        return fiscal.project(session, tenant, order_id)


@seller.get("/orders/{order_id}/fiscal-documents")
def seller_fiscal_documents(tenant_id: TenantId, order_id: str, user_id: SellerUser, response: Response):
    require_fiscal()
    with seller_session(tenant_id, user_id, "orders.read") as session:
        orders = storage.table(session, "orders")
        if session.scalar(select(orders.c.id).where(orders.c.tenant_id == tenant_id, orders.c.id == order_id)) is None:
            raise error(wire.AdapterError("checkout_fiscal_not_found"))
        accepted_order_headers(session, tenant_id, order_id, response)
        return fiscal.project(session, tenant_id, order_id)


@storefront.post("/orders/{order_id}/payment")
def payment(order_id: str, request: Request, data: PaymentChoice, credentials: BuyerBearer, guest_session: GuestSession = None):
    tenant = tenant_for_request(request)
    try:
        with session_scope(tenant_id=tenant) as session:
            order, hold = owned_payment(session, tenant, order_id, request, credentials, guest_session, lock=True)
            if data.expected_money is not None:
                recorded = storage.operation(session, tenant, "payment", order_id)
                if order_money(order, hold, recorded) != data.expected_money.model_dump():
                    raise wire.AdapterError("checkout_adapter_order_total_changed")
            if hold.payment_id is None:
                require_store_policy(tenant)
            row, start = flow.prepare_payment(session, tenant, order, hold, data.profile_id, data.profile_version,
                                              data.method_id, request.url.hostname)
        return flow.dispatch(row, start)
    except wire.AdapterError as exc:
        raise error(exc) from None


@storefront.post("/orders/{order_id}/payment/cancel")
def cancel_payment(order_id: str, request: Request, credentials: BuyerBearer, guest_session: GuestSession = None):
    tenant = tenant_for_request(request)
    try:
        with session_scope(tenant_id=tenant) as session:
            owned_payment(session, tenant, order_id, request, credentials, guest_session)
            row = storage.operation(session, tenant, "payment", order_id)
            if row is None:
                raise wire.AdapterError("checkout_adapter_operation_not_found")
        return flow.dispatch(row, cancel=True)
    except wire.AdapterError as exc:
        raise error(exc) from None


@seller.post("/orders/{order_id}/shipment")
@seller.post("/orders/{order_id}/shipments/{target}")
def shipment(tenant_id: TenantId, order_id: str, user_id: SellerUser, target: wire.ID | None = None,
             data: ShipmentGroup | None = None):
    require_enabled()
    try:
        with seller_session(tenant_id, user_id, "orders.write", write=True) as session:
            row, start = flow.prepare_shipment(session, tenant_id, order_id, target, data.parcel_ids if data else None)
        return flow.dispatch(row, start)
    except wire.AdapterError as exc:
        raise error(exc) from None


@seller.get("/orders/{order_id}/shipment")
@seller.get("/orders/{order_id}/shipments/{target}")
def shipment_status(tenant_id: TenantId, order_id: str, user_id: SellerUser, target: str | None = None):
    require_enabled()
    return flow.public_operation(read_shipment(tenant_id, order_id, user_id, target))


def read_shipment(tenant_id, order_id, user_id, target, *, write=False):
    with seller_session(tenant_id, user_id, "orders.write" if write else "orders.read", write=write) as session:
        try:
            row = flow.shipment_operation(session, tenant_id, order_id, target)
            if row is None:
                raise wire.AdapterError("checkout_adapter_operation_not_found")
        except wire.AdapterError as exc:
            raise error(exc) from None
    return row


def perform_shipment_action(tenant_id, order_id, target, user_id, action, *, legacy_cancel=False):
    with seller_session(tenant_id, user_id, "orders.write", write=True) as session:
        shipment = flow.shipment_operation(session, tenant_id, order_id, target, locked=True)
        if shipment is None:
            raise wire.AdapterError("checkout_adapter_operation_not_found")
        if legacy_cancel and (shipment["result"] or {}).get("status") in flow.TERMINAL_SHIPMENTS:
            return flow.public_operation(shipment)
        adapter, manifest, profile = shipment_actions.adapter_for(session, shipment)
        async_action = f"shipping.{action}-async" in manifest.capabilities
        if async_action:
            if not shipment_actions.enabled():
                raise wire.AdapterError("checkout_adapter_method_unavailable")
            context = storage.context(profile)
            row, start = shipment_actions.reserve(session, shipment, action)
        elif not legacy_cancel:
            raise wire.AdapterError("checkout_adapter_method_unavailable")
    if not async_action:
        return flow.dispatch(shipment, cancel=True)
    outcome = shipment_actions.dispatch(shipment, row, adapter, context, start=start)
    if legacy_cancel:
        return flow.public_operation(read_shipment(tenant_id, order_id, user_id, target))
    return shipment_actions.public(outcome)


@seller.post("/orders/{order_id}/shipments/{target}/cancel")
def cancel_shipment(tenant_id: TenantId, order_id: str, target: wire.ID, user_id: SellerUser):
    require_enabled()
    try:
        return perform_shipment_action(tenant_id, order_id, target, user_id, "cancel", legacy_cancel=True)
    except wire.AdapterError as exc:
        raise error(exc) from None


@seller.post("/orders/{order_id}/shipments/{target}/actions/{action}")
def start_shipment_action(tenant_id: TenantId, order_id: str, target: wire.ID, action: wire.ShipmentAction,
                          user_id: SellerUser, response: Response):
    require_enabled()
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return perform_shipment_action(tenant_id, order_id, target, user_id, action)
    except wire.AdapterError as exc:
        raise error(exc) from None


@seller.get("/orders/{order_id}/shipments/{target}/actions/{action}")
def shipment_action_status(tenant_id: TenantId, order_id: str, target: wire.ID, action: wire.ShipmentAction,
                           user_id: SellerUser, response: Response):
    require_enabled()
    try:
        if not shipment_actions.enabled():
            raise wire.AdapterError("checkout_shipment_action_not_found")
        with seller_session(tenant_id, user_id, "orders.read") as session:
            shipment = flow.shipment_operation(session, tenant_id, order_id, target)
            row = shipment_actions.action_for(session, shipment, action) if shipment is not None else None
            if row is None:
                raise wire.AdapterError("checkout_shipment_action_not_found")
            response.headers["Cache-Control"] = "private, no-store"
            return shipment_actions.public(row)
    except wire.AdapterError as exc:
        raise error(exc) from None


@seller.get("/orders/{order_id}/shipments/{target}/label")
def shipment_label(tenant_id: TenantId, order_id: str, target: wire.ID, user_id: SellerUser):
    require_enabled()
    try:
        return Response(flow.shipment_label(read_shipment(tenant_id, order_id, user_id, target)),
                        media_type="application/pdf", headers={"Cache-Control": "private, no-store",
                        "Content-Disposition": "attachment; filename=shipment.pdf", "X-Content-Type-Options": "nosniff"})
    except wire.AdapterError as exc:
        raise error(exc) from None


@seller.get("/logistics/packaging")
def packaging(tenant_id: TenantId, user_id: SellerUser):
    require_enabled()
    with seller_session(tenant_id, user_id, "integrations.manage") as session:
        current = logistics.rule(session, tenant_id)
        return {"version": current["version"], **current["contents"]} if current else {"version":None}


@seller.put("/logistics/packaging")
def set_packaging(tenant_id: TenantId, user_id: SellerUser, data: logistics.Rules):
    require_enabled()
    with seller_session(tenant_id, user_id, "integrations.manage", write=True) as session:
        try:
            return logistics.save_rule(session, tenant_id, data)
        except wire.AdapterError as exc:
            raise error(exc) from None


@seller.put("/logistics/offers/{offer_id}")
def set_metrics(tenant_id: TenantId, user_id: SellerUser, offer_id: str, data: logistics.Metrics):
    require_enabled()
    with seller_session(tenant_id, user_id, "catalog.write", write=True) as session:
        try:
            return logistics.update_offer(session, tenant_id, offer_id, data)
        except wire.AdapterError as exc:
            raise error(exc) from None


@storefront.get("/orders/{order_id}/shipments")
def buyer_shipments(order_id: str, request: Request, credentials: BuyerBearer, guest_session: GuestSession = None):
    tenant = tenant_for_request(request)
    with session_scope(tenant_id=tenant) as session:
        owned_payment(session, tenant, order_id, request, credentials, guest_session)
        projection = flow.shipment_projection(session, tenant, order_id)
        if projection is None:
            return {"shipments": [], "delivery": None}
        shipment_rows = projection.pop("shipments")
        return {"shipments": shipment_rows, "delivery": projection}


@seller.get("/orders/{order_id}/refunds")
def refund_options(tenant_id: TenantId, order_id: str, user_id: SellerUser):
    require_enabled()
    try:
        with seller_session(tenant_id, user_id, "orders.read", owner_only=True) as session:
            return refunds.options(session,tenant_id,order_id)
    except wire.AdapterError as exc:
        raise error(exc) from None


@seller.post("/orders/{order_id}/refunds")
def refund(tenant_id: TenantId, order_id: str, user_id: SellerUser, data: refunds.RefundRequest,
           key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]{1,128}$")]):
    require_enabled()
    try:
        with seller_session(tenant_id,user_id,"orders.write",write=True,owner_only=True) as session:
            owner_revision = refund_owner_revision(session, tenant_id)
            payment, return_row, start = refunds.reserve(session, tenant_id, order_id, user_id, key, data, owner_revision)
        if start:
            with seller_session(tenant_id, user_id, "orders.write", write=True, owner_only=True) as session:
                changed = refund_owner_revision(session, tenant_id) != owner_revision
                if changed:
                    refunds.release_stale_queued(session, tenant_id, payment_id=payment["id"])
                    start = False
                else:
                    start = refunds.claim(session, return_row)
                    if not start:
                        refunds.release_stale_queued(session, tenant_id, payment_id=payment["id"])
                        current = next((row for row in refunds.records(session, tenant_id, payment)
                                        if row["id"] == return_row["id"]), None)
                        if current is None:
                            raise wire.AdapterError("checkout_refund_not_found")
                        return_row = current
            if changed:
                raise wire.AdapterError("checkout_refund_owner_changed")
            if start:
                return_row = {**return_row, "result": {"dispatch_state": "in_flight"}}
        return refunds.dispatch(payment, return_row, start)
    except wire.AdapterError as exc:
        raise error(exc) from None


def refund_owner_revision(session, tenant_id):
    revision = session.scalar(text(
        "SELECT revision FROM saas_connector_owner_revisions WHERE tenant_id=:tenant"
    ), {"tenant": tenant_id})
    if revision is None:
        raise wire.AdapterError("checkout_refund_owner_changed")
    return revision
