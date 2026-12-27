"""Tenant-scoped profile snapshots and checkout intents for installed adapters."""

import json
import os
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import func, insert, select, text

from ..table_metadata import reflected_tables
from . import checkout_adapters as wire
from .checkout_common import provider_encryption_key

PROFILE = "checkout_adapter_profiles"
QUOTE = "checkout_adapter_quotes"
OPERATION = "checkout_adapter_operations"


def table(session, name):
    value, = reflected_tables(session, name)
    return value


def lock(session, tenant, key):
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": json.dumps(["checkout-adapter/v1", tenant, str(key)])})


def profiles(session, tenant, identity=None, version=None):
    source = table(session, PROFILE)
    query = select(source).where(source.c.tenant_id == tenant)
    if identity is None:
        latest = select(func.max(source.c.id)).where(source.c.tenant_id == tenant).group_by(source.c.profile_id)
        return session.execute(query.where(source.c.id.in_(latest)).order_by(source.c.profile_id)).mappings()
    query = query.where(source.c.profile_id == identity)
    if version is not None:
        query = query.where(source.c.version == version)
    return session.execute(query.order_by(source.c.id.desc()).limit(1)).mappings().one_or_none()


def _aad(row):
    values = {key: row[key] for key in ("tenant_id", "kind", "adapter_id", "adapter_version", "country", "currency", "settings", "disabled")}
    values.update(contract=wire.CONTRACT, profile_id=str(row["profile_id"]), version=str(row["version"]))
    return json.dumps(values, sort_keys=True, separators=(",", ":")).encode()


def _encryption():
    key = provider_encryption_key()
    if key is None:
        raise wire.AdapterError("checkout_adapter_storage_unavailable")
    return AESGCM(key)


def context(profile):
    value = bytes(profile["secrets"])
    try:
        secrets = json.loads(_encryption().decrypt(value[:12], value[12:], _aad(profile)))
    except (ValueError, TypeError, InvalidTag):
        raise wire.AdapterError("checkout_adapter_storage_unavailable") from None
    return {"tenant_id": profile["tenant_id"], "profile_id": str(profile["profile_id"]),
            "profile_version": str(profile["version"]), "country": profile["country"],
            "currency": profile["currency"], "settings": profile["settings"], "secrets": secrets}


def current(session, tenant, identity, kind, method=None):
    profile = profiles(session, tenant, identity)
    if (profile is None or profile["kind"] != kind or profile["disabled"]
            or not wire.allowed(tenant, kind, profile["adapter_id"])):
        raise wire.AdapterError("checkout_adapter_profile_unavailable")
    adapter, manifest = wire.installed(kind, profile["adapter_id"], profile["adapter_version"])
    if method is not None and not any(option.id == method for option in manifest.methods):
        raise wire.AdapterError("checkout_adapter_method_unavailable")
    return profile, adapter, manifest


def save(session, row, secrets):
    row = {**row, "version": uuid4()}
    nonce = os.urandom(12)
    row["secrets"] = nonce + _encryption().encrypt(nonce, json.dumps(secrets).encode(), _aad(row))
    session.execute(insert(table(session, PROFILE)).values(row))
    return row


def profile_view(profile):
    return {key: profile[key] for key in ("profile_id", "version", "kind", "adapter_id", "adapter_version",
                                          "country", "currency", "settings", "disabled")}


def operation(session, tenant, kind, order_id, *, target="", locked=False):
    source = table(session, OPERATION)
    query = select(source).where(source.c.tenant_id == tenant, source.c.kind == kind, source.c.order_id == order_id, source.c.target == target)
    if locked:
        query = query.with_for_update()
    return session.execute(query).mappings().one_or_none()
