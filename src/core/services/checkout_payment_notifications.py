"""Private notification hints for existing installed payment operations."""

import json
import os
import re
from datetime import timedelta
from hashlib import sha256
from typing import Annotated
from uuid import UUID

from pydantic import Field, StringConstraints, TypeAdapter
from sqlalchemy import delete, func, insert, select, text, update

from ..db import session_scope
from ..mw.tenant import integration_access_mode
from . import checkout_adapter_storage as storage
from . import checkout_adapters as wire
from .checkout_private_transport import call_adapter

PATH = "/internal/v1/checkout-adapters/payment-notifications"
BINDINGS = "checkout_payment_notification_bindings"
EVENTS = "checkout_payment_notification_events"
MAX_BODY_BYTES = 16_384
EVENT_WINDOW = timedelta(hours=24)
WAKE_WINDOW = timedelta(minutes=5)
MAX_EVENTS = 128

RouteId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")]
HeaderName = Annotated[str, StringConstraints(pattern=r"^(content-type|signature(-input)?|x-[a-z0-9-]{1,61})$")]
OpaqueKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]
_PENDING = ("unknown", "pending")


class Route(wire.Wire):
    tenant_id: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    profile_id: UUID
    profile_version: UUID
    headers: Annotated[frozenset[HeaderName], Field(max_length=8)] = frozenset()


class Verified(wire.Wire):
    binding: OpaqueKey
    event_key: OpaqueKey


_routes = TypeAdapter(dict[RouteId, Route])
_key = TypeAdapter(OpaqueKey)


def enabled():
    return (wire.enabled() and integration_access_mode() == "saas"
            and os.getenv("CHECKOUT_ADAPTERS_V1_RECONCILIATION") == "1"
            and os.getenv("CHECKOUT_ADAPTER_PAYMENT_NOTIFICATIONS_V1") == "1")


def route_for(route_id):
    raw = os.getenv("CHECKOUT_ADAPTER_PAYMENT_NOTIFICATION_ROUTES", "")
    if not enabled() or not raw or len(raw) > 16_384:
        return None
    try:
        # Reject repeated route or configuration keys instead of silently choosing a profile.
        data = _routes.validate_python(json.loads(raw, object_pairs_hook=_unique_keys))
        return data.get(route_id)
    except (ValueError, RecursionError):
        return None


def _unique_keys(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate notification route key")
    return values


def _digest(key):
    return sha256(key.encode("ascii")).digest()


def bind(session, row, adapter, manifest, context):
    if not enabled() or wire.PAYMENT_NOTIFICATION not in manifest.capabilities:
        return
    try:
        request = {"order_id": row["order_id"], "operation_id": str(row["id"])}
        binding = _key.validate_python(call_adapter(adapter.payment_notification_binding, context, request))
    except Exception:
        raise wire.AdapterError("checkout_adapter_notification_binding_unavailable") from None
    data = {field: row[field] for field in ("tenant_id", "profile_id", "profile_version")}
    session.execute(insert(storage.table(session, BINDINGS)).values(
        **data, operation_id=row["id"], binding_hash=_digest(binding),
    ))


def verify_and_queue(route, body, headers):
    tenant = route.tenant_id
    with session_scope(tenant_id=tenant) as session:
        if not session.scalar(text("SELECT enabled FROM tenants WHERE id=:tenant"), {"tenant": tenant}):
            return False
        profile = storage.profiles(session, tenant, route.profile_id, route.profile_version)
        if profile is None or profile["kind"] != "payment" or profile["disabled"]:
            return False
        try:
            adapter, manifest = wire.installed("payment", profile["adapter_id"], profile["adapter_version"])
            if wire.PAYMENT_NOTIFICATION not in manifest.capabilities:
                return False
            context = storage.context(profile)
        except wire.AdapterError:
            return False
    try:
        result = call_adapter(adapter.verify_payment_notification, context, {"body": body, "headers": headers})
        verified = Verified.model_validate(result) if result is not None else None
    except Exception:
        return False
    if verified is None:
        return False

    with session_scope(tenant_id=tenant) as session:
        bindings = storage.table(session, BINDINGS)
        events = storage.table(session, EVENTS)
        operations = storage.table(session, storage.OPERATION)
        binding = session.execute(select(bindings, operations.c.result).join(
            operations, (operations.c.tenant_id == bindings.c.tenant_id) & (operations.c.id == bindings.c.operation_id),
        ).where(
            bindings.c.tenant_id == tenant, bindings.c.profile_id == route.profile_id,
            bindings.c.profile_version == route.profile_version, bindings.c.binding_hash == _digest(verified.binding),
            operations.c.kind == "payment", operations.c.profile_id == route.profile_id,
            operations.c.profile_version == route.profile_version,
            operations.c.result["dispatch_state"].astext.is_distinct_from("queued"),
        ).with_for_update(of=bindings)).mappings().one_or_none()
        if binding is None:
            return False
        if (binding["result"] or {}).get("status", "unknown") not in _PENDING:
            return True

        # Use the database clock after serializing this operation's admissions.
        now = session.scalar(select(func.clock_timestamp()))
        scope = (events.c.tenant_id == tenant, events.c.operation_id == binding["operation_id"])
        session.execute(delete(events).where(*scope, events.c.expires_at <= now))
        event_hash = _digest(verified.event_key)
        if session.scalar(select(events.c.event_hash).where(*scope, events.c.event_hash == event_hash)) is not None:
            return True
        if session.scalar(select(func.count()).select_from(events).where(*scope)) >= MAX_EVENTS:
            return True
        session.execute(insert(events).values(tenant_id=tenant, operation_id=binding["operation_id"],
                                               event_hash=event_hash, expires_at=now + EVENT_WINDOW))
        if binding["wake_at"] is None or binding["wake_at"] <= now - WAKE_WINDOW:
            session.execute(update(bindings).where(bindings.c.tenant_id == tenant,
                                                   bindings.c.operation_id == binding["operation_id"]).values(wake_at=now))
    return True


def take_wake(session, tenant):
    """Claim a hint for one read. Ordinary work remains the retry path."""
    item = session.execute(text("""
        SELECT b.operation_id, o.order_id
        FROM checkout_payment_notification_bindings AS b
        JOIN checkout_adapter_operations AS o ON (o.tenant_id, o.id) = (b.tenant_id, b.operation_id)
        WHERE b.tenant_id = :tenant AND b.wake_at > statement_timestamp() - :window
          AND o.kind = 'payment' AND (o.profile_id, o.profile_version) = (b.profile_id, b.profile_version)
          AND COALESCE(o.result->>'status', 'unknown') IN ('unknown','pending')
          AND o.result->>'dispatch_state' IS DISTINCT FROM 'queued'
        ORDER BY b.wake_at, b.operation_id LIMIT 1 FOR UPDATE OF b SKIP LOCKED
    """), {"tenant": tenant, "window": WAKE_WINDOW}).one_or_none()
    if item is not None:
        session.execute(text("""
            UPDATE checkout_payment_notification_bindings SET wake_at=NULL
            WHERE tenant_id=:tenant AND operation_id=:id
        """), {"tenant": tenant, "id": item.operation_id})
    return item
