"""Server-side payment configuration for checkout."""

import json
import os
import re
from dataclasses import dataclass, replace
from typing import Literal
from urllib.parse import quote
from uuid import UUID

import httpx

from ..mw.tenant import integration_access_mode
from ..services.checkout_provider_profiles import (
    REF_PREFIX, decrypt_credentials, profile_lock, seller_profile, seller_provider_allowed, seller_return_url,
)
from .connectors import dev_payments_enabled, get_connector
from .connectors.dev import DEV_PROVIDER_NAME
from .connectors.yookassa import YOOKASSA_TEST_PROVIDER_NAME, YooKassaTestConnector
from .connectors.yookassa_backend import yookassa_connector_type
from .receipts import ReceiptConfig


LEGACY_SECRET_REF = "YOOKASSA_TEST_SECRET_KEY"
_SECRET_REF = re.compile(r"[A-Z_][A-Z0-9_]*")


@dataclass(frozen=True)
class CheckoutPaymentConfig:
    provider: str
    shop_id: str | None = None
    return_url: str | None = None
    secret_ref: str | None = None
    receipt: ReceiptConfig | None = None


def _legacy_yookassa(tenant_id: str) -> YooKassaTestConnector:
    if tenant_id != os.getenv("YOOKASSA_TEST_TENANT_ID", "default"):
        raise ValueError("payment_provider_unavailable")
    return get_connector(YOOKASSA_TEST_PROVIDER_NAME)


def _configured_yookassa(
    config: CheckoutPaymentConfig, *, read_deadline: float | None = None,
) -> YooKassaTestConnector:
    sandbox_enabled = dev_payments_enabled() or os.getenv("YOOKASSA_TEST_ENABLED") == "1"
    if (
        not sandbox_enabled
        or not isinstance(config.secret_ref, str)
        or not _SECRET_REF.fullmatch(config.secret_ref)
        or config.secret_ref == LEGACY_SECRET_REF
        or not isinstance(config.shop_id, str)
        or not isinstance(config.return_url, str)
    ):
        raise ValueError("payment_provider_unavailable")
    return yookassa_connector_type()(
        config.shop_id, os.getenv(config.secret_ref, ""), config.return_url, read_deadline=read_deadline,
    )


def _payment_profiles(raw: str) -> dict:
    try:
        profiles = json.loads(raw)
    except ValueError:
        raise ValueError("payment_provider_unavailable") from None
    return profiles if isinstance(profiles, dict) else {}


def _shop_profile(raw: str, tenant_id: str) -> CheckoutPaymentConfig:
    profile = _payment_profiles(raw).get(tenant_id)
    if profile == {"provider": DEV_PROVIDER_NAME}:
        get_connector(DEV_PROVIDER_NAME)
        return CheckoutPaymentConfig(DEV_PROVIDER_NAME)
    required = {"provider", "shop_id", "return_url", "secret_ref"}
    if (
        not isinstance(profile, dict)
        or not required <= profile.keys() <= required | {"receipt"}
        or profile["provider"] != YOOKASSA_TEST_PROVIDER_NAME
    ):
        raise ValueError("payment_provider_unavailable")
    if "receipt" in profile:
        profile["receipt"] = ReceiptConfig.from_profile(profile["receipt"])
    return CheckoutPaymentConfig(**profile)


def operator_storefront_yookassa(tenant_id: str) -> tuple[Literal["disabled", "test", "misconfigured"], CheckoutPaymentConfig | None]:
    if integration_access_mode() != "saas":
        return "disabled", None
    try:
        raw = os.getenv("AGENT_TENANT_PAYMENT_CONFIG", "{}") or "{}"
        profiles = json.loads(raw)
        if not isinstance(profiles, dict):
            return "misconfigured", None
        if tenant_id not in profiles or profiles[tenant_id] == {"provider": DEV_PROVIDER_NAME}:
            return "disabled", None
        config = _shop_profile(raw, tenant_id)
        _configured_yookassa(config)
    except (ValueError, RecursionError):
        return "misconfigured", None
    return "test", config

def _managed_checkout_payment(session, row, *, currency: str, preferred_host: str | None = None,
                              quote_id: str | None = None) -> CheckoutPaymentConfig:
    if (row.settings is None or os.getenv("YOOKASSA_TEST_ENABLED") != "1"
            or not seller_provider_allowed(row.tenant_id, "yookassa")):
        raise ValueError("payment_provider_unavailable")
    if currency != "RUB":
        raise ValueError("invalid_payment_currency")
    return_url = seller_return_url(session, row.tenant_id, preferred_host=preferred_host)
    if quote_id is not None:
        return_url = return_url.removesuffix("/checkout/return") + "/agent-checkout/quotes/" + quote(quote_id, safe="")
    settings = row.settings
    receipt = ReceiptConfig.from_profile(settings["receipt"]) if "receipt" in settings else None
    credentials = decrypt_credentials(row)
    connector = yookassa_connector_type()(settings["shop_id"], credentials["secret_key"], return_url)
    return CheckoutPaymentConfig(YOOKASSA_TEST_PROVIDER_NAME, connector.shop_id, return_url,
                                 REF_PREFIX + str(row.version), receipt)


def storefront_yookassa_status(tenant_id: str, *, session=None) -> Literal["disabled", "test", "misconfigured"]:
    if integration_access_mode() != "saas":
        return "disabled"
    row = seller_profile(session, tenant_id, "yookassa") if session is not None else None
    if row is None:
        return operator_storefront_yookassa(tenant_id)[0]
    if row.settings is None or not seller_provider_allowed(tenant_id, "yookassa") or os.getenv("YOOKASSA_TEST_ENABLED") != "1":
        return "disabled"
    try:
        _managed_checkout_payment(session, row, currency="RUB")
    except ValueError:
        return "misconfigured"
    return "test"


def resolve_storefront_payment(tenant_id: str, *, order_id: str, currency: str, session=None,
                               preferred_host: str | None = None) -> CheckoutPaymentConfig:
    """Resolve the shop profile without contacting the provider."""
    row = None
    if session is not None and integration_access_mode() == "saas":
        profile_lock(session, tenant_id, "yookassa")
        row = seller_profile(session, tenant_id, "yookassa")
    config = (_managed_checkout_payment(session, row, currency=currency, preferred_host=preferred_host) if row is not None
              else _shop_profile(os.getenv("AGENT_TENANT_PAYMENT_CONFIG", "{}"), tenant_id))
    if config.provider == YOOKASSA_TEST_PROVIDER_NAME:
        if row is None:
            _configured_yookassa(config)
        if currency != "RUB":
            raise ValueError("invalid_payment_currency")
        return_url = httpx.URL(config.return_url).copy_set_param("order_id", order_id)
        return replace(config, return_url=str(return_url))
    return config


def resolve_checkout_payment(tenant_id: str, *, currency: str, session=None, quote_id: str | None = None) -> CheckoutPaymentConfig:
    """Resolve and validate the payment profile before creating a reservation."""
    if session is not None and integration_access_mode() == "saas":
        profile_lock(session, tenant_id, "yookassa")
        row = seller_profile(session, tenant_id, "yookassa")
        if row is not None:
            return _managed_checkout_payment(session, row, currency=currency, quote_id=quote_id)
    raw = os.getenv("AGENT_TENANT_PAYMENT_CONFIG")
    if raw:
        config = _shop_profile(raw, tenant_id)
        if config.provider == YOOKASSA_TEST_PROVIDER_NAME:
            connector = _configured_yookassa(config)
            if currency != "RUB":
                raise ValueError("invalid_payment_currency")
            if config.receipt is None:
                connector.verify_shop()
        return config

    provider = os.getenv("AGENT_PAYMENT_PROVIDER", DEV_PROVIDER_NAME).lower()
    if provider == DEV_PROVIDER_NAME:
        get_connector(provider)
        return CheckoutPaymentConfig(provider)
    if provider != YOOKASSA_TEST_PROVIDER_NAME:
        raise ValueError("payment_provider_unavailable")
    connector = _legacy_yookassa(tenant_id)
    _verify_test_shop(connector, currency)
    return CheckoutPaymentConfig(provider, connector.shop_id, connector.return_url, LEGACY_SECRET_REF)


def _verify_test_shop(connector: YooKassaTestConnector, currency: str) -> None:
    if currency != "RUB":
        raise ValueError("invalid_payment_currency")
    connector.verify_shop()


def is_managed_reference(value) -> bool:
    return isinstance(value, str) and value.startswith(REF_PREFIX)


def require_new_yookassa_dispatch(session, reservation) -> None:
    """Serialize starting a provider operation with disabling the profile."""
    if integration_access_mode() != "saas":
        return
    tenant_id = reservation.tenant_id
    profile_lock(session, tenant_id, "yookassa")
    row = seller_profile(session, tenant_id, "yookassa")
    if row is None and not is_managed_reference(reservation.payment_secret_ref):
        return
    if (row is None or row.settings is None or REF_PREFIX + str(row.version) != reservation.payment_secret_ref
            or not seller_provider_allowed(tenant_id, "yookassa") or os.getenv("YOOKASSA_TEST_ENABLED") != "1"):
        raise ValueError("payment_provider_unavailable")


def _historical_yookassa(session, reservation, *, read_deadline=None) -> YooKassaTestConnector:
    try:
        version = UUID(reservation.payment_secret_ref.removeprefix(REF_PREFIX))
    except (ValueError, AttributeError):
        raise ValueError("payment_provider_unavailable") from None
    if session is None or os.getenv("YOOKASSA_TEST_ENABLED") != "1":
        raise ValueError("payment_provider_unavailable")
    row = seller_profile(session, reservation.tenant_id, "yookassa", version=version)
    if row is None or row.settings is None or row.settings["shop_id"] != reservation.payment_shop_id:
        raise ValueError("payment_provider_unavailable")
    credentials = decrypt_credentials(row)
    return yookassa_connector_type()(row.settings["shop_id"], credentials["secret_key"],
                                    reservation.payment_return_url, read_deadline=read_deadline)


def reserved_yookassa(reservation, *, session=None) -> YooKassaTestConnector:
    """Use the reserved reference even after the tenant's profile changes."""
    secret_ref = reservation.payment_secret_ref
    if is_managed_reference(secret_ref):
        return _historical_yookassa(session, reservation)
    if secret_ref in (None, LEGACY_SECRET_REF):
        connector = _legacy_yookassa(reservation.tenant_id)
        if connector.shop_id != reservation.payment_shop_id:
            raise ValueError("payment_provider_unavailable")
        return connector
    return _configured_yookassa(CheckoutPaymentConfig(
        YOOKASSA_TEST_PROVIDER_NAME, reservation.payment_shop_id,
        reservation.payment_return_url, secret_ref,
    ))


def reconciliation_tenants() -> set[str]:
    try:
        profiles = _payment_profiles(os.getenv("AGENT_TENANT_PAYMENT_CONFIG", "{}"))
    except ValueError:
        return set()
    return {tenant for tenant, profile in profiles.items()
            if isinstance(profile, dict) and profile.get("provider") == YOOKASSA_TEST_PROVIDER_NAME}


def reconciliation_yookassa(reservation, *, deadline: float, session=None) -> YooKassaTestConnector:
    """Use the authorized historical binding for seller-managed payments."""
    if is_managed_reference(reservation.payment_secret_ref):
        return _historical_yookassa(session, reservation, read_deadline=deadline)
    config = _shop_profile(os.getenv("AGENT_TENANT_PAYMENT_CONFIG", "{}"), reservation.tenant_id)
    if (
        config.provider != YOOKASSA_TEST_PROVIDER_NAME
        or reservation.payment_provider != config.provider
        or reservation.payment_shop_id != config.shop_id
        or reservation.payment_secret_ref != config.secret_ref
    ):
        raise ValueError("payment_provider_unavailable")
    return _configured_yookassa(config, read_deadline=deadline)
