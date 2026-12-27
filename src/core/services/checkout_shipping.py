"""Operator-scoped test carrier configuration and signed checkout quotes."""

from __future__ import annotations

import hmac
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, func, insert, select, text

from ..mw.tenant import integration_access_mode
from ..table_metadata import reflected_tables
from .cdek_dispatch import make_dispatch, seal
from .checkout_legacy_ports import LoadedPort, legacy_port, pin_for
from .checkout_common import claim_quote_attempt as claim_quote_attempt
from .checkout_provider_profiles import decrypt_credentials, profile_lock, seller_profile, seller_provider_allowed
from .checkout_provider_schemas import ProviderStatus

QUOTE_TTL = timedelta(minutes=10)
MAX_PACKAGES = 100
_TOKEN = re.compile(r"([0-9a-f]{32})\.([0-9a-f]{64})")


@dataclass(frozen=True, repr=False)
class CarrierConfiguration:
    port: LoadedPort
    profile: BaseModel
    client: object
    signing_key: bytes
    fingerprint: str
    version: UUID | None = None


def _sign(key: bytes, purpose: str, *parts: str) -> str:
    value = json.dumps([purpose, *parts], ensure_ascii=True, separators=(",", ":")).encode()
    return hmac.digest(key, value, sha256).hex()


def shipping_signing_key() -> bytes:
    signing_key = os.getenv("CHECKOUT_SHIPPING_QUOTE_SECRET", "").encode()
    if len(signing_key) < 32 or not signing_key.strip():
        raise ValueError("shipping_provider_unavailable")
    return signing_key


def build_carrier(tenant_id, profile, credentials, *, port=None, version=None):
    port = port or legacy_port("shipping")
    signing_key = shipping_signing_key()
    client = port.adapter.make_client(profile, credentials)
    if profile.delivery_mode and not all(callable(getattr(client, method, None)) for method in (
        "create_shipment", "fetch_shipment", "cancel_shipment", "request_label", "fetch_label"
    )):
        raise ValueError("shipping_dispatch_unavailable")
    parts = [tenant_id, json.dumps(profile.model_dump(exclude_none=True), sort_keys=True),
             *(credentials[key] for key in sorted(credentials))]
    if version is not None:
        parts.append(str(version))
    fingerprint = _sign(signing_key, f"{port.pin.adapter_id}-profile-v1", *parts)
    return CarrierConfiguration(port, profile, client, signing_key, fingerprint, version)


def operator_carrier_configuration(tenant_id, *, adapter_id=None) -> tuple[ProviderStatus, CarrierConfiguration | None]:
    try:
        pin = pin_for("shipping", adapter_id)
        if integration_access_mode() != "saas" or pin is None or pin.env("enabled") != "1":
            return "disabled", None
        profiles = json.loads(pin.env("operator_settings", "{}"))
        if not isinstance(profiles, dict):
            return "misconfigured", None
        if tenant_id not in profiles:
            return "disabled", None
        port = legacy_port("shipping", pin.adapter_id)
        profile = port.adapter.parse_operator_settings(profiles[tenant_id])
        credentials = {key.removesuffix("_ref"): os.getenv(value, "")
                       for key, value in profile.model_dump().items() if key.endswith("_ref")}
        return "test", build_carrier(tenant_id, profile, credentials, port=port)
    except (ValueError, RecursionError):
        return "misconfigured", None


def carrier_configuration(tenant_id, *, session=None, adapter_id=None) -> tuple[ProviderStatus, CarrierConfiguration | None]:
    try:
        pin = pin_for("shipping", adapter_id)
        if integration_access_mode() != "saas" or pin is None or pin.env("enabled") != "1":
            return "disabled", None
        row = seller_profile(session, tenant_id, pin.adapter_id) if session is not None else None
        if row is None:
            return operator_carrier_configuration(tenant_id, adapter_id=pin.adapter_id)
        if row.settings is None or not seller_provider_allowed(tenant_id, pin.adapter_id):
            return "disabled", None
        port = legacy_port("shipping", pin.adapter_id)
        profile = port.adapter.parse_settings(row.settings)
        return "test", build_carrier(tenant_id, profile, decrypt_credentials(row), port=port, version=row.version)
    except (ValueError, RecursionError):
        return "misconfigured", None


def shipping_error(status: int, code: str) -> HTTPException:
    return HTTPException(status, detail={"code": code})


def carrier_packages(config, quantities):
    try:
        return config.port.adapter.packages(config.profile, quantities)
    except ValueError:
        raise shipping_error(422, "shipping_packages_unavailable") from None


def get_carrier_quote(config, city_code, packages):
    try:
        return config.port.adapter.quote(config.client, config.profile, city_code, packages)
    except ValueError as exc:
        if str(exc) == "shipping_tariff_unavailable":
            raise shipping_error(422, "shipping_tariff_unavailable") from None
        raise shipping_error(503, "shipping_provider_unavailable") from None


def save_quote(session, tenant_id: str, terms_version: str, config: CarrierConfiguration,
               city_code: int, quantities: dict[str, int], quote: BaseModel) -> tuple[str, datetime]:
    quote_id = uuid4()
    signature = _sign(config.signing_key, "shipping-quote-v1", tenant_id, quote_id.hex)
    expires_at = datetime.now(timezone.utc) + QUOTE_TTL
    quotes, = reflected_tables(session, "checkout_shipping_quotes")
    session.execute(insert(quotes).values(
        id=quote_id, tenant_id=tenant_id, expires_at=expires_at, terms_version=terms_version,
        profile_hash=config.fingerprint, items=quantities,
        quote={**quote.model_dump(), "city_code": city_code, "tariff_code": config.profile.tariff_code},
    ))
    return f"{quote_id.hex}.{signature}", expires_at


def shipping_for_order(session, tenant_id: str, terms, quantities,
                       token: str | None, pickup_point: str | None, *, adapter_id: str, order_id: str,
                       recipient_name: str | None, recipient_phone: str | None,
                       recipient_address: str | None) -> tuple[dict, Decimal]:
    invalid = shipping_error(409, "shipping_quote_invalid")
    try:
        pin = pin_for("shipping", adapter_id)
    except ValueError:
        raise invalid from None
    if pin is None:
        raise invalid
    profile_lock(session, tenant_id, pin.adapter_id)
    _, config = carrier_configuration(tenant_id, session=session, adapter_id=pin.adapter_id)
    identity = _TOKEN.fullmatch(token or "")
    if terms is None or terms.settings is None or config is None or identity is None:
        raise invalid
    quote_id, supplied = identity.groups()
    expected = _sign(config.signing_key, "shipping-quote-v1", tenant_id, quote_id)
    if not hmac.compare_digest(supplied, expected):
        raise invalid
    quotes, = reflected_tables(session, "checkout_shipping_quotes")
    row = session.execute(select(quotes).where(
        quotes.c.id == UUID(hex=quote_id), quotes.c.tenant_id == tenant_id,
        quotes.c.expires_at > func.clock_timestamp(), quotes.c.terms_version == terms.version,
        quotes.c.profile_hash == config.fingerprint,
    )).mappings().one_or_none()
    if row is None or row["items"] != quantities:
        raise invalid
    estimate = row["quote"]
    mode = config.profile.delivery_mode
    shipping = {
        "method": "carrier", "fee": estimate["fee"], "provider": config.port.pin.persisted_id,
        "city_code": estimate["city_code"], "tariff_code": estimate["tariff_code"],
        "min_days": estimate["min_days"], "max_days": estimate["max_days"], "currency": estimate["currency"],
    }
    try:
        shipping.update(config.port.adapter.pickup_selection(estimate, config.profile, pickup_point))
    except ValueError as exc:
        if str(exc) == "shipping_pickup_point_unexpected":
            raise shipping_error(422, "shipping_pickup_point_unexpected") from None
        raise shipping_error(409, "shipping_pickup_point_invalid") from None
    if mode:
        try:
            dispatch = make_dispatch(session, tenant_id, config, quantities, recipient_name,
                                     recipient_phone, recipient_address)
        except ValueError:
            raise shipping_error(422, "shipping_recipient_invalid") from None
        shipping["dispatch"] = seal(config.signing_key, tenant_id, order_id, shipping, dispatch)
    elif any(v is not None for v in (recipient_name, recipient_phone, recipient_address)):
        raise shipping_error(422, "shipping_recipient_unexpected")
    return shipping, Decimal(estimate["fee"])


def cleanup_shipping_quotes(session, tenant_id: str) -> None:
    quotes, = reflected_tables(session, "checkout_shipping_quotes")
    session.execute(delete(quotes).where(quotes.c.tenant_id == tenant_id, quotes.c.expires_at <= func.now()))
