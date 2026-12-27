"""Public test provider discovery and carrier estimate for a verified storefront."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..db import session_scope
from ..mw.tenant import get_tenant_id
from ..payments.checkout_config import storefront_payment_status
from ..repositories.agent_checkout import AgentCheckoutRepository
from ..services.checkout_shipping import (
    MAX_PACKAGES,
    carrier_packages,
    carrier_configuration,
    claim_quote_attempt,
    get_carrier_quote,
    save_quote,
    shipping_error,
)
from ..services.checkout_provider_profiles import profile_lock
from ..services.checkout_provider_schemas import (
    HISTORICAL_CARRIER, HISTORICAL_PAYMENT, CarrierQuote, PositiveInt, ShippingCity,
)
from ..services.saas_legal import mode as legal_mode, require_store_policy, store_access_error
from .sale_terms import SaleTermsRepository, configured_sale_settings

router = APIRouter(tags=["checkout"])


class ShippingProvider(BaseModel):
    id: Literal["cdek"] = "cdek"
    cities: list[ShippingCity]
    delivery_mode: Literal["pickup_point", "door"] | None = None


class CheckoutProviders(BaseModel):
    payment: Literal["yookassa-test"] | None
    shipping: list[ShippingProvider]


class ShippingItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    offer_id: Annotated[str, Field(min_length=1, max_length=64)]
    qty: Annotated[Decimal, Field(ge=1, le=MAX_PACKAGES, multiple_of=1)]

    @field_validator("qty", mode="before")
    @classmethod
    def require_number(cls, value):
        if type(value) not in (int, float, Decimal):
            raise ValueError("A numeric quantity is required")
        return value


class CheckoutShippingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["cdek"]
    city_code: PositiveInt
    items: list[ShippingItem] = Field(min_length=1, max_length=MAX_PACKAGES)


class CheckoutShippingQuote(CarrierQuote):
    provider: Literal["cdek"] = "cdek"
    quote_id: str
    expires_at: datetime
    delivery_mode: Literal["pickup_point", "door"] | None = None


@router.get("/checkout/providers", operation_id="getCheckoutProviders", response_model=CheckoutProviders, response_model_exclude_unset=True)
def checkout_providers() -> CheckoutProviders:
    tenant_id = get_tenant_id()
    if store_access_error(tenant_id):
        return CheckoutProviders(payment=None, shipping=[])
    strict = legal_mode() != "pilot"
    shipping = []
    with session_scope() as session:
        terms = SaleTermsRepository(session, tenant_id)
        if strict and configured_sale_settings(terms.current(lock=False)) is None:
            return CheckoutProviders(payment=None, shipping=[])
        status = storefront_payment_status(tenant_id, session=session, adapter_id=HISTORICAL_PAYMENT)
        payment = "yookassa-test" if status == "test" else None
        _, config = carrier_configuration(tenant_id, session=session, adapter_id=HISTORICAL_CARRIER)
        if config is not None and (strict or configured_sale_settings(terms.current(lock=False)) is not None):
            mode = config.profile.delivery_mode
            shipping.append(ShippingProvider(id="cdek", cities=[city.model_dump() for city in config.profile.cities],
                                             **({"delivery_mode": mode} if mode else {})))
    return CheckoutProviders(payment=payment, shipping=shipping)


@router.post("/checkout/shipping/quote", operation_id="quoteCheckoutShipping", response_model=CheckoutShippingQuote, response_model_exclude_none=True)
def shipping_quote(payload: CheckoutShippingRequest) -> CheckoutShippingQuote:
    tenant_id = get_tenant_id()
    require_store_policy(tenant_id)
    with session_scope() as session:
        status, config = carrier_configuration(tenant_id, session=session, adapter_id=payload.provider)
        if config is None:
            if status == "misconfigured":
                raise shipping_error(503, "shipping_provider_unavailable")
            raise shipping_error(422, "shipping_provider_disabled")
        if payload.city_code not in {city.code for city in config.profile.cities}:
            raise shipping_error(422, "shipping_city_unavailable")
        quantities: dict[str, int] = {}
        for item in payload.items:
            quantities[item.offer_id] = quantities.get(item.offer_id, 0) + int(item.qty)
        packages = carrier_packages(config, quantities)
        terms = SaleTermsRepository(session, tenant_id).current(lock=False)
        if configured_sale_settings(terms) is None:
            raise shipping_error(422, "shipping_sale_terms_unavailable")
        estimate_currency = "RUB"  # Currency defined by the historical 0.1.47 response DTO.
        catalog = AgentCheckoutRepository(session, tenant_id)
        rows = {row.id: row for row in catalog.catalog_rows(quantities.keys(), [])}
        for offer_id, qty in quantities.items():
            row = rows.get(offer_id)
            if (row is None or row.currency != estimate_currency or row.amount is None or not row.amount.is_finite()
                    or row.amount < 0 or row.qty is None or not row.qty.is_finite() or row.qty < qty):
                raise shipping_error(422, "shipping_item_unavailable")
        claim_quote_attempt(session, tenant_id)

    estimate = get_carrier_quote(config, payload.city_code, packages)
    with session_scope() as session:
        current = SaleTermsRepository(session, tenant_id).current()
        profile_lock(session, tenant_id, config.port.pin.adapter_id)
        _, current_config = carrier_configuration(tenant_id, session=session, adapter_id=config.port.pin.adapter_id)
        if (current is None or current.version != terms.version or current_config is None
                or current_config.fingerprint != config.fingerprint):
            raise shipping_error(422, "shipping_configuration_changed")
        quote_id, expires_at = save_quote(session, tenant_id, current.version, config, payload.city_code, quantities, estimate)
    return CheckoutShippingQuote(**estimate.model_dump(), quote_id=quote_id, expires_at=expires_at,
                                 delivery_mode=config.profile.delivery_mode)
