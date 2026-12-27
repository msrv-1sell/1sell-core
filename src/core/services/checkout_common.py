"""Shared profile storage, storefront redirects and shipping quote budget."""

import base64
import binascii
import os
import re

from fastapi import HTTPException
from sqlalchemy import text

from ..mw.tenant import DNS_LABEL, managed_storefront_hostname, verified_domains

QUOTES_PER_MINUTE = 20
_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}=?")
_LOCAL_DOMAIN_SUFFIXES = {"lan", "local", "localdomain", "localhost", "internal", "invalid", "home", "arpa"}


def provider_encryption_key() -> bytes | None:
    value = os.getenv("CHECKOUT_PROVIDER_ENCRYPTION_KEY", "")
    if not _KEY_PATTERN.fullmatch(value):
        return None
    try:
        return base64.b64decode(value.rstrip("=") + "=", altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        return None


def _storefront_domain(host: str) -> bool:
    labels = host.split(".")
    return (len(host) <= 253 and len(labels) >= 2 and labels[-1] not in _LOCAL_DOMAIN_SUFFIXES
            and any(char.isalpha() for char in labels[-1]) and all(DNS_LABEL.fullmatch(label) for label in labels))


def seller_return_url(session, tenant_id: str, *, preferred_host: str | None = None) -> str:
    managed = managed_storefront_hostname(session, tenant_id)
    domains = verified_domains()
    if not isinstance(domains, dict):
        raise ValueError("payment_provider_unavailable")
    eligible = {host for host, linked in domains.items() if linked == tenant_id and _storefront_domain(host)}
    if managed is not None and _storefront_domain(managed) and domains.get(managed, tenant_id) == tenant_id:
        eligible.add(managed)
    else:
        managed = None
    if preferred_host in eligible:
        host = preferred_host
    elif managed is not None:
        host = managed
    elif len(eligible) == 1:
        host, = eligible
    else:
        raise ValueError("payment_provider_unavailable")
    return f"https://{host}/checkout/return"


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
        raise HTTPException(429, detail={"code": "shipping_quote_rate_limited"})
