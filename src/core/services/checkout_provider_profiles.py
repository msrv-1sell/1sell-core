"""Store and obtain immutable, authenticated test provider profile revisions."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import insert, null, select, text

from ..mw.tenant import DNS_LABEL, integration_access_mode, managed_storefront_hostname, verified_domains
from ..table_metadata import reflected_tables
from .checkout_provider_schemas import Provider

REF_PREFIX = "seller-checkout:"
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


def seller_provider_allowed(tenant_id: str, provider: Provider) -> bool:
    if integration_access_mode() != "saas":
        return False
    try:
        profiles = json.loads(os.getenv("CHECKOUT_SELLER_PROVIDERS", "{}"))
    except (ValueError, RecursionError):
        return False
    providers = profiles.get(tenant_id) if isinstance(profiles, dict) else None
    return isinstance(providers, list) and all(item in ("yookassa", "cdek") for item in providers) and provider in providers


def profile_lock(session, tenant_id: str, provider: Provider, *, write=False) -> None:
    lock = "pg_advisory_xact_lock" if write else "pg_advisory_xact_lock_shared"
    session.execute(text(f"SELECT {lock}(hashtextextended(:key, 0))"), {
        "key": json.dumps(["checkout-provider", tenant_id, provider]),
    })


def seller_profile(session, tenant_id: str, provider: Provider, *, version: UUID | None = None):
    profiles, = reflected_tables(session, "checkout_provider_profiles")
    query = select(profiles).where(profiles.c.tenant_id == tenant_id, profiles.c.provider == provider)
    if version is not None:
        query = query.where(profiles.c.version == version)
    else:
        query = query.order_by(profiles.c.id.desc()).limit(1)
    return session.execute(query).one_or_none()


def last_credential_revision(session, tenant_id: str, provider: Provider):
    profiles, = reflected_tables(session, "checkout_provider_profiles")
    return session.execute(select(profiles).where(
        profiles.c.tenant_id == tenant_id, profiles.c.provider == provider, profiles.c.credentials.is_not(None),
    ).order_by(profiles.c.id.desc()).limit(1)).one_or_none()


def _aad(tenant_id, provider, version, settings) -> bytes:
    return json.dumps(["checkout-provider-v1", tenant_id, provider, str(version), settings],
                      sort_keys=True, separators=(",", ":")).encode()


def decrypt_credentials(profile) -> dict:
    key = provider_encryption_key()
    if key is None or profile.credentials is None:
        raise ValueError("checkout_provider_storage_unavailable")
    try:
        stored = bytes(profile.credentials)
        nonce, encrypted = stored[:12], stored[12:]
        return json.loads(AESGCM(key).decrypt(nonce, encrypted, _aad(
            profile.tenant_id, profile.provider, profile.version, profile.settings,
        )))
    except (InvalidTag, ValueError, TypeError):
        raise ValueError("checkout_provider_storage_unavailable") from None


def append_profile(session, tenant_id: str, provider: Provider, settings: dict | None,
                   credentials: dict | None) -> UUID:
    profiles, = reflected_tables(session, "checkout_provider_profiles")
    version, encrypted = uuid4(), None
    if credentials is not None:
        key = provider_encryption_key()
        if key is None:
            raise ValueError("checkout_provider_storage_unavailable")
        nonce = os.urandom(12)
        encrypted = nonce + AESGCM(key).encrypt(nonce, json.dumps(credentials).encode(),
                                               _aad(tenant_id, provider, version, settings))
    session.execute(insert(profiles).values(tenant_id=tenant_id, provider=provider, version=version,
                                           settings=settings if settings is not None else null(), credentials=encrypted))
    return version


def audit_profile(session, tenant_id: str, provider: Provider, actor_id: int,
                  action: str, result: str, version: UUID | None) -> None:
    table, = reflected_tables(session, "checkout_provider_audit")
    session.execute(insert(table).values(tenant_id=tenant_id, provider=provider, actor_id=actor_id,
                                        action=action, result=result, version=version))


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
