"""Server-side payment configuration for checkout."""

import json
import os
import re
from dataclasses import dataclass, replace
from typing import Literal

import httpx

from ..mw.tenant import integration_access_mode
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


def storefront_yookassa_status(tenant_id: str) -> Literal["disabled", "test", "misconfigured"]:
    if integration_access_mode() != "saas":
        return "disabled"
    try:
        raw = os.getenv("AGENT_TENANT_PAYMENT_CONFIG", "{}") or "{}"
        profiles = json.loads(raw)
        if not isinstance(profiles, dict):
            return "misconfigured"
        if tenant_id not in profiles or profiles[tenant_id] == {"provider": DEV_PROVIDER_NAME}:
            return "disabled"
        config = _shop_profile(raw, tenant_id)
        _configured_yookassa(config)
    except (ValueError, RecursionError):
        return "misconfigured"
    return "test"


def resolve_storefront_payment(tenant_id: str, *, order_id: str, currency: str) -> CheckoutPaymentConfig:
    """Resolve an explicit shop profile without contacting the provider."""
    config = _shop_profile(os.getenv("AGENT_TENANT_PAYMENT_CONFIG", "{}"), tenant_id)
    if config.provider == YOOKASSA_TEST_PROVIDER_NAME:
        _configured_yookassa(config)
        if currency != "RUB":
            raise ValueError("invalid_payment_currency")
        return_url = httpx.URL(config.return_url).copy_set_param("order_id", order_id)
        return replace(config, return_url=str(return_url))
    return config


def resolve_checkout_payment(tenant_id: str, *, currency: str) -> CheckoutPaymentConfig:
    """Resolve and validate the payment profile before creating a reservation."""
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


def reserved_yookassa(reservation) -> YooKassaTestConnector:
    """Use the reserved reference even after the tenant's profile changes."""
    secret_ref = reservation.payment_secret_ref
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


def reconciliation_yookassa(reservation, *, deadline: float) -> YooKassaTestConnector:
    """Require the current shop binding as well as the original reservation."""
    config = _shop_profile(os.getenv("AGENT_TENANT_PAYMENT_CONFIG", "{}"), reservation.tenant_id)
    if (
        config.provider != YOOKASSA_TEST_PROVIDER_NAME
        or reservation.payment_provider != config.provider
        or reservation.payment_shop_id != config.shop_id
        or reservation.payment_secret_ref != config.secret_ref
    ):
        raise ValueError("payment_provider_unavailable")
    return _configured_yookassa(config, read_deadline=deadline)
