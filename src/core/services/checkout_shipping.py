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
from typing import Annotated, Literal, Protocol
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import BaseModel, Field, StrictInt, StringConstraints, ValidationError, model_validator
from sqlalchemy import delete, func, insert, select, text

from ..mw.tenant import integration_access_mode
from ..table_metadata import reflected_tables
from .cdek_dispatch import make_dispatch, seal
from .checkout_provider_profiles import decrypt_credentials, profile_lock, seller_profile, seller_provider_allowed
from .checkout_provider_schemas import CdekSettings, Display, ProviderStatus

QUOTE_TTL = timedelta(minutes=10)
MAX_PACKAGES = 100
QUOTES_PER_MINUTE = 20
EnvRef = Annotated[str, StringConstraints(pattern=r"^[A-Z_][A-Z0-9_]*$")]
PointCode = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
_TOKEN = re.compile(r"([0-9a-f]{32})\.([0-9a-f]{64})")


class CdekProfile(CdekSettings):
    client_id_ref: EnvRef
    client_secret_ref: EnvRef


class PickupPoint(BaseModel):
    code: PointCode
    address: Display


class CarrierQuote(BaseModel):
    fee: Annotated[str, StringConstraints(pattern=r"^[0-9]{1,10}\.[0-9]{2}$")]
    currency: Literal["RUB"]
    min_days: Annotated[StrictInt, Field(ge=0, le=365)]
    max_days: Annotated[StrictInt, Field(ge=0, le=365)]
    points: list[PickupPoint]

    @model_validator(mode="after")
    def consistent_estimate(self):
        if self.min_days > self.max_days or len({point.code for point in self.points}) != len(self.points):
            raise ValueError("Invalid estimate")
        return self


class CdekQuoter(Protocol):
    def quote(self, *, origin_city_code: int, destination_city_code: int, tariff_code: int,
              packages: list[dict]) -> dict: ...


@dataclass(frozen=True, repr=False)
class CdekConfiguration:
    profile: CdekSettings
    client: CdekQuoter
    error: type[ValueError]
    signing_key: bytes
    fingerprint: str
    version: UUID | None = None


def _sign(key: bytes, purpose: str, *parts: str) -> str:
    value = json.dumps([purpose, *parts], ensure_ascii=True, separators=(",", ":")).encode()
    return hmac.digest(key, value, sha256).hex()


def _cdek_package():
    # The standalone Core image can run without this opt-in package.
    from onesell_connector_cdek import CdekClient, CdekError

    return CdekClient, CdekError


def cdek_signing_key() -> bytes:
    signing_key = os.getenv("CHECKOUT_SHIPPING_QUOTE_SECRET", "").encode()
    if len(signing_key) < 32 or not signing_key.strip():
        raise ValueError("shipping_provider_unavailable")
    return signing_key


def build_cdek(tenant_id: str, profile: CdekSettings, client_id: str, client_secret: str,
               *, version=None) -> CdekConfiguration:
    signing_key = cdek_signing_key()
    client_class, error_class = _cdek_package()
    client = client_class(client_id, client_secret)
    if profile.delivery_mode and not all(callable(getattr(client, method, None)) for method in (
        "create_shipment", "fetch_shipment", "cancel_shipment", "request_label", "fetch_label"
    )):
        raise ValueError("shipping_dispatch_unavailable")
    parts = [tenant_id, json.dumps(profile.model_dump(exclude_none=True), sort_keys=True), client_id, client_secret]
    if version is not None:
        parts.append(str(version))
    fingerprint = _sign(signing_key, "cdek-profile-v1", *parts)
    return CdekConfiguration(profile, client, error_class, signing_key, fingerprint, version)


def operator_cdek_configuration(tenant_id: str) -> tuple[ProviderStatus, CdekConfiguration | None]:
    if integration_access_mode() != "saas" or os.getenv("CDEK_TEST_ENABLED") != "1":
        return "disabled", None
    try:
        profiles = json.loads(os.getenv("CDEK_TEST_TENANT_CONFIG", "{}"))
        if not isinstance(profiles, dict):
            return "misconfigured", None
        if tenant_id not in profiles:
            return "disabled", None
        profile = CdekProfile.model_validate(profiles[tenant_id])
        return "test", build_cdek(tenant_id, profile, os.getenv(profile.client_id_ref, ""),
                                  os.getenv(profile.client_secret_ref, ""))
    except (ImportError, ValueError, RecursionError):
        return "misconfigured", None


def cdek_configuration(tenant_id: str, *, session=None) -> tuple[ProviderStatus, CdekConfiguration | None]:
    if integration_access_mode() != "saas" or os.getenv("CDEK_TEST_ENABLED") != "1":
        return "disabled", None
    row = seller_profile(session, tenant_id, "cdek") if session is not None else None
    if row is None:
        return operator_cdek_configuration(tenant_id)
    if row.settings is None or not seller_provider_allowed(tenant_id, "cdek"):
        return "disabled", None
    try:
        profile = CdekSettings.model_validate(row.settings)
        credentials = decrypt_credentials(row)
        return "test", build_cdek(tenant_id, profile, **credentials, version=row.version)
    except (ImportError, ValueError, RecursionError):
        return "misconfigured", None


def shipping_error(status: int, code: str) -> HTTPException:
    return HTTPException(status, detail={"code": code})


def carrier_packages(config: CdekConfiguration, quantities) -> list[dict]:
    if any(qty != int(qty) or offer not in config.profile.packages for offer, qty in quantities.items()):
        raise shipping_error(422, "shipping_packages_unavailable")
    if not 1 <= sum(quantities.values()) <= MAX_PACKAGES:
        raise shipping_error(422, "shipping_packages_unavailable")
    return [config.profile.packages[offer].model_dump()
            for offer, qty in sorted(quantities.items()) for _ in range(int(qty))]


def claim_quote_attempt(session, tenant_id: str) -> None:
    # Commit the attempt before doing any network I/O. Both provider failures and
    # successful requests consume the same shop's budget across Core workers.
    allowed = session.scalar(text("""
        INSERT INTO checkout_shipping_rate (tenant_id, minute, attempts)
        VALUES (:tenant, date_trunc('minute', statement_timestamp()), 1)
        ON CONFLICT (tenant_id) DO UPDATE SET
            minute = EXCLUDED.minute,
            attempts = CASE WHEN checkout_shipping_rate.minute < EXCLUDED.minute
                            THEN 1 ELSE checkout_shipping_rate.attempts + 1 END
        WHERE checkout_shipping_rate.minute < EXCLUDED.minute
           OR (checkout_shipping_rate.minute = EXCLUDED.minute AND checkout_shipping_rate.attempts < :cap)
        RETURNING attempts
    """), {"tenant": tenant_id, "cap": QUOTES_PER_MINUTE})
    if allowed is None:
        raise shipping_error(429, "shipping_quote_rate_limited")


def get_cdek_quote(config: CdekConfiguration, city_code: int, packages: list[dict]) -> CarrierQuote:
    try:
        data = config.client.quote(origin_city_code=config.profile.origin_city_code,
                                   destination_city_code=city_code, tariff_code=config.profile.tariff_code,
                                   packages=packages)
    except config.error as exc:
        if str(exc) in {"cdek_no_points", "cdek_no_tariff", "cdek_invalid_packages",
                        "cdek_invalid_city", "cdek_invalid_tariff"}:
            raise shipping_error(422, "shipping_tariff_unavailable") from None
        raise shipping_error(503, "shipping_provider_unavailable") from None
    try:
        result = CarrierQuote.model_validate(data)
        if bool(result.points) == (config.profile.delivery_mode == "door"):
            raise shipping_error(503, "shipping_provider_unavailable")
        return result
    except ValidationError:
        raise shipping_error(503, "shipping_provider_unavailable") from None


def save_quote(session, tenant_id: str, terms_version: str, config: CdekConfiguration,
               city_code: int, quantities: dict[str, int], quote: CarrierQuote) -> tuple[str, datetime]:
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
                       token: str | None, pickup_point: str | None, *, order_id: str,
                       recipient_name: str | None, recipient_phone: str | None,
                       recipient_address: str | None) -> tuple[dict, Decimal]:
    invalid = shipping_error(409, "shipping_quote_invalid")
    profile_lock(session, tenant_id, "cdek")
    _, config = cdek_configuration(tenant_id, session=session)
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
        "method": "carrier", "fee": estimate["fee"], "provider": "cdek",
        "city_code": estimate["city_code"], "tariff_code": estimate["tariff_code"],
        "min_days": estimate["min_days"], "max_days": estimate["max_days"], "currency": estimate["currency"],
    }
    if mode == "door":
        if pickup_point is not None:
            raise shipping_error(422, "shipping_pickup_point_unexpected")
        shipping["address"] = {"display": "Курьерская доставка"}
    else:
        point = next((point for point in estimate["points"] if point["code"] == pickup_point), None)
        if point is None:
            raise shipping_error(409, "shipping_pickup_point_invalid")
        shipping.update(pickup_point_code=point["code"], address={"display": point["address"]})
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
