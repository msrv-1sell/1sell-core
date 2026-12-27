"""Resolve operator and seller checkout bindings without changing saved credentials."""

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import os
from urllib.parse import quote
from uuid import UUID

import httpx
from pydantic import ValidationError

from ..mw.tenant import integration_access_mode
from ..services.checkout_legacy_ports import legacy_port, pin_for
from ..services.checkout_provider_profiles import (
    REF_PREFIX, decrypt_credentials, profile_lock, seller_profile, seller_provider_allowed, seller_return_url,
)
from .connectors import dev_payments_enabled, get_connector
from .connectors.dev import DEV_PROVIDER_NAME


@dataclass(frozen=True)
class CheckoutPaymentConfig:
    provider: str
    shop_id: str | None = None
    return_url: str | None = None
    secret_ref: str | None = None
    receipt: object | None = None


def payment_pin(provider=None):
    if provider is None or provider == DEV_PROVIDER_NAME:
        return None
    return pin_for("payment", provider, persisted=True)


def historic_payment(provider):
    return payment_pin(provider) is not None


def _instance(provider=None):
    return legacy_port("payment", provider, persisted=provider is not None)


def _require_currency(port, currency):
    if port.adapter.accepts_currency(currency) is not True:
        raise ValueError("invalid_payment_currency")


def _validated(parse, *args, **kwargs):
    try:
        return parse(*args, **kwargs)
    except ValidationError:
        raise ValueError("payment_provider_unavailable") from None


def _make_client(port, settings, credentials, return_url, *, read_deadline=None):
    return _validated(port.adapter.make_client, settings, credentials,
                      return_url=return_url, read_deadline=read_deadline)


def _single_account(port, tenant_id, *, read_deadline=None):
    pin = port.pin
    if tenant_id != pin.env("single_tenant", "default") or not dev_payments_enabled():
        raise ValueError("payment_provider_unavailable")
    settings = _validated(port.adapter.parse_settings, {"shop_id": pin.env("single_shop")})
    return _make_client(port, settings, {"secret_key": pin.env("single_secret")},
                        pin.env("single_return_url"), read_deadline=read_deadline)


def configured_payment(config, *, read_deadline=None):
    port = _instance(config.provider)
    pin = port.pin
    if (not dev_payments_enabled() and pin.env("enabled") != "1"
            or not config.secret_ref or config.secret_ref == pin.environment.get("single_secret")):
        raise ValueError("payment_provider_unavailable")
    draft = _validated(port.adapter.parse_operator_settings, {
        "provider": config.provider, "shop_id": config.shop_id, "return_url": config.return_url,
        "secret_ref": config.secret_ref,
    })
    settings = _validated(port.adapter.parse_settings, {"shop_id": draft.shop_id})
    return _make_client(port, settings, {"secret_key": os.getenv(draft.secret_ref, "")},
                        draft.return_url, read_deadline=read_deadline)


def _operator_profiles(raw):
    try:
        profiles = json.loads(raw)
    except ValueError:
        raise ValueError("payment_provider_unavailable") from None
    if not isinstance(profiles, dict):
        raise ValueError("payment_provider_unavailable")
    return profiles


def _shop_profile(raw, tenant_id):
    profile = _operator_profiles(raw).get(tenant_id)
    if profile == {"provider": DEV_PROVIDER_NAME}:
        get_connector(DEV_PROVIDER_NAME)
        return CheckoutPaymentConfig(DEV_PROVIDER_NAME)
    if not isinstance(profile, dict) or not isinstance(profile.get("provider"), str):
        raise ValueError("payment_provider_unavailable")
    port = _instance(profile["provider"])
    draft = _validated(port.adapter.parse_operator_settings, profile)
    receipt = port.adapter.receipt_config(draft.receipt.model_dump(exclude_none=True)) if draft.receipt else None
    return CheckoutPaymentConfig(port.pin.persisted_id, draft.shop_id, draft.return_url, draft.secret_ref, receipt)


def operator_payment_configuration(tenant_id, adapter_id=None):
    if integration_access_mode() != "saas":
        return "disabled", None
    try:
        raw = os.getenv("AGENT_TENANT_PAYMENT_CONFIG", "{}") or "{}"
        profiles = _operator_profiles(raw)
        if tenant_id not in profiles or profiles[tenant_id] == {"provider": DEV_PROVIDER_NAME}:
            return "disabled", None
        config = _shop_profile(raw, tenant_id)
        if adapter_id is not None and _instance(config.provider).pin.adapter_id != adapter_id:
            return "disabled", None
        configured_payment(config)
    except (ValueError, RecursionError):
        return "misconfigured", None
    return "test", config


def _managed_checkout_payment(session, row, port, *, currency=None, preferred_host=None, quote_id=None):
    pin = port.pin
    if (row.settings is None or pin.env("enabled") != "1"
            or not seller_provider_allowed(row.tenant_id, pin.adapter_id)):
        raise ValueError("payment_provider_unavailable")
    if currency is not None:
        _require_currency(port, currency)
    return_url = seller_return_url(session, row.tenant_id, preferred_host=preferred_host)
    if quote_id is not None:
        return_url = return_url.removesuffix("/checkout/return") + "/agent-checkout/quotes/" + quote(quote_id, safe="")
    settings = _validated(port.adapter.parse_settings, row.settings)
    receipt = port.adapter.receipt_config(row.settings["receipt"]) if "receipt" in row.settings else None
    connector = _make_client(port, settings, decrypt_credentials(row), return_url)
    return CheckoutPaymentConfig(pin.persisted_id, connector.shop_id, return_url, REF_PREFIX + str(row.version), receipt)


def storefront_payment_status(tenant_id, *, session=None, adapter_id=None):
    if integration_access_mode() != "saas":
        return "disabled"
    pin = pin_for("payment", adapter_id)
    row = seller_profile(session, tenant_id, pin.adapter_id) if session is not None and pin else None
    if row is None:
        return operator_payment_configuration(tenant_id, adapter_id)[0]
    if row.settings is None or not seller_provider_allowed(tenant_id, pin.adapter_id) or pin.env("enabled") != "1":
        return "disabled"
    try:
        _managed_checkout_payment(session, row, legacy_port("payment", pin.adapter_id))
    except ValueError:
        return "misconfigured"
    return "test"


def _managed_profile(session, tenant_id, adapter_id=None):
    if session is None or integration_access_mode() != "saas":
        return None, None
    pin = pin_for("payment", adapter_id)
    if pin is None:
        return None, None
    profile_lock(session, tenant_id, pin.adapter_id)
    row = seller_profile(session, tenant_id, pin.adapter_id)
    return (row, legacy_port("payment", pin.adapter_id)) if row is not None else (None, None)


def resolve_storefront_payment(tenant_id, *, order_id, currency, session=None, preferred_host=None, adapter_id=None):
    row, port = _managed_profile(session, tenant_id, adapter_id)
    config = (_managed_checkout_payment(session, row, port, currency=currency, preferred_host=preferred_host) if row is not None
              else _shop_profile(os.getenv("AGENT_TENANT_PAYMENT_CONFIG", "{}"), tenant_id))
    if historic_payment(config.provider):
        if row is None:
            port = _instance(config.provider)
            if adapter_id is not None and port.pin.adapter_id != adapter_id:
                raise ValueError("payment_provider_unavailable")
            configured_payment(config)
            _require_currency(port, currency)
        return replace(config, return_url=str(httpx.URL(config.return_url).copy_set_param("order_id", order_id)))
    return config


def resolve_checkout_payment(tenant_id, *, currency, session=None, quote_id=None):
    row, port = _managed_profile(session, tenant_id)
    if row is not None:
        return _managed_checkout_payment(session, row, port, currency=currency, quote_id=quote_id)
    raw = os.getenv("AGENT_TENANT_PAYMENT_CONFIG")
    if raw:
        config = _shop_profile(raw, tenant_id)
        if historic_payment(config.provider):
            port = _instance(config.provider)
            connector = configured_payment(config)
            _require_currency(port, currency)
            if config.receipt is None:
                connector.verify_shop()
        return config

    provider = os.getenv("AGENT_PAYMENT_PROVIDER", DEV_PROVIDER_NAME).lower()
    if provider == DEV_PROVIDER_NAME:
        get_connector(provider)
        return CheckoutPaymentConfig(provider)
    port = _instance(provider)
    _require_currency(port, currency)
    connector = _single_account(port, tenant_id)
    connector.verify_shop()
    return CheckoutPaymentConfig(provider, connector.shop_id, connector.return_url,
                                 port.pin.environment.get("single_secret"))


def is_managed_reference(value):
    return isinstance(value, str) and value.startswith(REF_PREFIX)


def require_new_payment_dispatch(session, reservation):
    if integration_access_mode() != "saas":
        return
    pin = _instance(reservation.payment_provider).pin
    tenant_id = reservation.tenant_id
    profile_lock(session, tenant_id, pin.adapter_id)
    row = seller_profile(session, tenant_id, pin.adapter_id)
    if row is None and not is_managed_reference(reservation.payment_secret_ref):
        return
    if (row is None or row.settings is None or REF_PREFIX + str(row.version) != reservation.payment_secret_ref
            or not seller_provider_allowed(tenant_id, pin.adapter_id) or pin.env("enabled") != "1"):
        raise ValueError("payment_provider_unavailable")


def _reserved_managed(session, reservation, port, *, read_deadline=None):
    try:
        identity = UUID(reservation.payment_secret_ref.removeprefix(REF_PREFIX))
    except (ValueError, AttributeError):
        raise ValueError("payment_provider_unavailable") from None
    if session is None or port.pin.env("enabled") != "1":
        raise ValueError("payment_provider_unavailable")
    row = seller_profile(session, reservation.tenant_id, port.pin.adapter_id, version=identity)
    if row is None or row.settings is None:
        raise ValueError("payment_provider_unavailable")
    settings = _validated(port.adapter.parse_settings, row.settings)
    if settings.shop_id != reservation.payment_shop_id:
        raise ValueError("payment_provider_unavailable")
    return _make_client(port, settings, decrypt_credentials(row), reservation.payment_return_url,
                        read_deadline=read_deadline)


def single_account_reference(provider, reference):
    pin = payment_pin(provider)
    return pin is not None and reference in (None, pin.environment.get("single_secret"))


def reserved_payment_connector(reservation, *, session=None):
    port = _instance(reservation.payment_provider)
    secret_ref = reservation.payment_secret_ref
    if is_managed_reference(secret_ref):
        return _reserved_managed(session, reservation, port)
    if single_account_reference(reservation.payment_provider, secret_ref):
        connector = _single_account(port, reservation.tenant_id)
        if connector.shop_id != reservation.payment_shop_id:
            raise ValueError("payment_provider_unavailable")
        return connector
    return configured_payment(CheckoutPaymentConfig(
        port.pin.persisted_id, reservation.payment_shop_id, reservation.payment_return_url, secret_ref,
    ))


def reconciliation_tenants():
    try:
        profiles = _operator_profiles(os.getenv("AGENT_TENANT_PAYMENT_CONFIG", "{}"))
    except ValueError:
        return set()
    return {tenant for tenant, profile in profiles.items()
            if isinstance(profile, dict) and historic_payment(profile.get("provider"))}


def reconciliation_connector(reservation, *, deadline, session=None):
    port = _instance(reservation.payment_provider)
    if is_managed_reference(reservation.payment_secret_ref):
        return _reserved_managed(session, reservation, port, read_deadline=deadline)
    config = _shop_profile(os.getenv("AGENT_TENANT_PAYMENT_CONFIG", "{}"), reservation.tenant_id)
    if (config.provider != port.pin.persisted_id
            or reservation.payment_shop_id != config.shop_id or reservation.payment_secret_ref != config.secret_ref):
        raise ValueError("payment_provider_unavailable")
    return configured_payment(config, read_deadline=deadline)


def payment_port(provider):
    return _instance(provider).adapter


def payment_retry_expired(reservation):
    if reservation.payment_reserved_at is None:
        return True
    try:
        retry_window = payment_port(reservation.payment_provider).retry_window()
    except ValueError:
        return True
    return datetime.now(timezone.utc) >= reservation.payment_reserved_at + retry_window
