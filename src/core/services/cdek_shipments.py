"""Merchant-initiated test shipments. No network calls inside DB transactions."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..db import session_scope
from .cdek_dispatch import unseal
from .checkout_shipping import shipping_signing_key
from .checkout_legacy_ports import LegacyPortUnavailable, configured_pins, legacy_port
from .saas_legal import require_store_policy
from .seller_memberships import lock_active_shop, require_membership


class ShipmentError(ValueError):
    """Expose only the constant code. Never serialize exception locals."""


class Carrier(Protocol):
    def create_shipment(self, **kwargs) -> dict: ...
    def fetch_shipment(self, **kwargs) -> dict: ...
    def cancel_shipment(self, **kwargs) -> dict: ...
    def request_label(self, **kwargs) -> str: ...
    def fetch_label(self, **kwargs) -> bytes | None: ...


@dataclass(frozen=True, repr=False)
class Profile:
    tenant_id: str
    fingerprint: str
    client: Carrier
    version: UUID | None = None


@dataclass(frozen=True)
class Shipment:
    status: str
    cdek_number: str | None
    cancel_requested: bool
    label_requested: bool
    refund_review_required: bool


_SCOPE = "tenant_id=:tenant AND order_id=:order"
_INVALID = "shipment_snapshot_invalid"


def _saved_provider(session, key):
    provider = session.scalar(text(f"""
        SELECT shipping->>'provider' FROM order_deliveries
        WHERE {_SCOPE} AND shipping->>'method'='carrier' AND shipping->>'managed_checkout' IS DISTINCT FROM 'true'
    """), key)
    _assert(isinstance(provider, str) and bool(provider), "shipment_profile_unavailable")
    return provider


def _policy(provider):
    try:
        return legacy_port("shipping", provider, persisted=True).adapter
    except LegacyPortUnavailable:
        raise ShipmentError("shipment_profile_unavailable") from None


def _carrier_rule(method, *args):
    try:
        return method(*args)
    except ValueError as exc:
        code = str(exc)
        if code not in {"shipment_status_invalid", "shipment_mismatch", "shipment_snapshot_missing",
                        "shipment_snapshot_invalid"}:
            code = "shipment_snapshot_invalid"
        raise ShipmentError(code) from None


def _public(session, row) -> Shipment:
    # A refund never automatically cancels a shipment or blocks its reconciliation.
    provider = _saved_provider(session, {"tenant": row["tenant_id"], "order": row["order_id"]})
    policy = _policy(provider)
    _carrier_rule(policy.stage_advances, row["status"], row["status"])
    review = not policy.is_terminal(row["status"]) and session.scalar(
        text("""
        SELECT EXISTS (
            SELECT FROM payments p JOIN payment_refunds r ON r.payment_id=p.id
            WHERE p.tenant_id=:tenant AND p.order_id=:order AND r.status <> 'failed'
        )
    """),
        {"tenant": row["tenant_id"], "order": row["order_id"]},
    )
    return Shipment(
        row["status"], row["cdek_number"], row["cancel_requested"], row["label_requested"], review
    )


def _assert(condition, code=_INVALID):
    if not condition:
        raise ShipmentError(code)


def _uuid(value):
    _assert(
        isinstance(value, str)
        and re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", value),
        "shipment_mismatch",
    )
    result = UUID(value)
    _assert(result.int, "shipment_mismatch")
    return result


@contextmanager
def _authorized(key, user_id, *, write=True):
    with session_scope(tenant_id=key["tenant"]) as session:
        if write:
            lock_active_shop(session, key["tenant"])
        require_membership(
            session, key["tenant"], user_id, "orders.write" if write else "orders.read"
        )
        yield session


def _existing(session, key, *, lock=False):
    statement = f"SELECT * FROM cdek_shipments WHERE {_SCOPE}" + (" FOR UPDATE" if lock else "")
    return session.execute(text(statement), key).mappings().one_or_none()


def _require_record(session, key, *, lock=False):
    record = _existing(session, key, lock=lock)
    _assert(record is not None, "shipment_not_found")
    return record


def _paid_order(session, key):
    # Lock the same payment used by the refund reservation before testing for refunds.
    try:
        providers = [pin.persisted_id for pin in configured_pins("payment")]
    except LegacyPortUnavailable:
        providers = []
    _assert(bool(providers), "shipment_paid_order_required")
    order = (
        session.execute(
            text("""
        SELECT o.total, d.shipping, p.id AS payment_id
        FROM agent_stock_reservations r
        JOIN orders o ON o.id=r.order_id AND o.tenant_id=r.tenant_id
        JOIN payments p ON p.tenant_id=r.tenant_id AND p.order_id=r.order_id AND p.id=r.payment_id
        JOIN order_deliveries d ON d.tenant_id=o.tenant_id AND d.order_id=o.id
        WHERE o.id=:order AND o.tenant_id=:tenant AND o.channel='web' AND o.status IN ('paid','packed')
          AND r.state='consumed' AND p.status='succeeded' AND p.provider=ANY(:historical_payments)
          AND r.payment_provider=p.provider AND r.payment_amount=p.amount AND r.currency=p.currency
          AND p.currency=d.shipping->>'currency' AND p.amount=o.total AND p.amount>0 AND NULLIF(p.provider_intent_id,'') IS NOT NULL
        FOR UPDATE OF p,o,r,d
    """),
            {**key, "historical_payments": providers},
        )
        .mappings()
        .one_or_none()
    )
    _assert(order is not None, "shipment_paid_order_required")
    conflict = session.scalar(
        text("""
        SELECT EXISTS(SELECT FROM payment_refunds WHERE payment_id=:payment AND status <> 'failed')
        OR EXISTS(SELECT FROM payment_discrepancies WHERE tenant_id=:tenant AND order_id=:order AND resolved_at IS NULL)
    """),
        {**key, "payment": order["payment_id"]},
    )
    _assert(not conflict, "shipment_payment_conflict")
    return order


def _prepare(session, key):
    order = _paid_order(session, key)
    shipping = order["shipping"]
    _assert(isinstance(shipping, dict) and shipping.get("method") == "carrier")
    try:
        dispatch = unseal(shipping_signing_key(), key["tenant"], key["order"], shipping)
    except ValueError:
        dispatch = None
    lines = session.execute(
        text(f"SELECT offer_id, qty, price FROM order_items WHERE {_SCOPE} ORDER BY id FOR SHARE"),
        key,
    ).all()
    provider = shipping.get("provider")
    _assert(isinstance(provider, str) and bool(provider), "shipment_profile_unavailable")
    return provider, _carrier_rule(_policy(provider).prepare_order, shipping, dispatch, lines, order["total"])



def _call(method, **kwargs):
    try:
        return method(**kwargs)
    except Exception:  # noqa: BLE001 - never expose the provider response or request
        failure = ShipmentError("shipment_provider_unavailable")
    raise failure


def _reference(row):
    return {
        "order_number": row["dispatch_id"].hex,
        "shipment_id": str(row["shipment_id"]) if row["shipment_id"] else None,
    }


class ShipmentService:
    def __init__(
        self,
        current: Callable[[Session, str, str], Profile | None],
        historical: Callable[[Session, str, str, UUID | None, str], Profile | None],
    ):
        self.current = current
        self.historical = historical

    def _resolve(self, session, key, provider, fingerprint, *, new=False, version=None):
        try:
            profile = (
                self.current(session, key["tenant"], provider)
                if new
                else self.historical(session, key["tenant"], provider, version, fingerprint)
            )
        except Exception:  # noqa: BLE001 - resolve encrypted profiles without leaking details
            profile = None
        _assert(
            isinstance(profile, Profile)
            and profile.tenant_id == key["tenant"]
            and profile.fingerprint == fingerprint
            and (new or profile.version == version),
            "shipment_profile_unavailable",
        )
        return profile

    def status(self, *, tenant_id: str, user_id: int, order_id: str) -> Shipment:
        key = {"tenant": tenant_id, "order": order_id}
        with _authorized(key, user_id, write=False) as session:
            return _public(session, _require_record(session, key))

    def create(self, *, tenant_id: str, user_id: int, order_id: str) -> Shipment:
        key = {"tenant": tenant_id, "order": order_id}
        with _authorized(key, user_id) as session:
            existing = _existing(session, key, lock=True)
            if existing is not None:
                return _public(session, existing)
            require_store_policy(tenant_id)
            provider, (fingerprint, expense, request) = _prepare(session, key)
            profile = self._resolve(session, key, provider, fingerprint, new=True)
            client = profile.client
            row = (
                session.execute(
                    text("""
                INSERT INTO cdek_shipments (tenant_id,order_id,dispatch_id,seller_user_id,profile_version,profile_hash,expense)
                VALUES (:tenant,:order,:dispatch,:actor,:profile_version,:fingerprint,CAST(:expense AS jsonb))
                ON CONFLICT (tenant_id,order_id) DO NOTHING RETURNING *
            """),
                    {
                        **key,
                        "dispatch": uuid4(),
                        "actor": user_id,
                        "fingerprint": fingerprint,
                        "profile_version": profile.version,
                        "expense": json.dumps(expense),
                    },
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return _public(session, _require_record(session, key))
        # The claim is committed before the only permitted POST, even if the worker dies here.
        result = _call(client.create_shipment, order_number=row["dispatch_id"].hex, **request)
        return self._record(key, user_id, row, result, provider)

    def reconcile(self, *, tenant_id: str, user_id: int, order_id: str) -> Shipment:
        key = {"tenant": tenant_id, "order": order_id}
        with _authorized(key, user_id) as session:
            row = _require_record(session, key)
            provider = _saved_provider(session, key)
            client = self._resolve(
                session, key, provider, row["profile_hash"], version=row["profile_version"]
            ).client
        result = _call(client.fetch_shipment, **_reference(row))
        return self._record(key, user_id, row, result, provider)

    def _record(self, key, user_id, previous, result, provider):
        policy = _policy(provider)
        observation = _carrier_rule(policy.observe_shipment, result, previous["dispatch_id"].hex)
        status, tracking, shipment = observation.stage, observation.tracking_number, observation.shipment_id
        with _authorized(key, user_id) as session:
            current = _require_record(session, key, lock=True)
            _assert(_saved_provider(session, key) == provider, "shipment_mismatch")
            _assert(current["dispatch_id"] == previous["dispatch_id"], "shipment_mismatch")
            if current["version"] != previous["version"] or shipment is None:
                return _public(session, current)
            _assert(
                current["shipment_id"] in (None, shipment)
                and (not tracking or current["cdek_number"] in (None, tracking)),
                "shipment_mismatch",
            )
            if not _carrier_rule(policy.stage_advances, current["status"], status):
                return _public(session, current)
            updated = (
                session.execute(
                    text(f"""
                UPDATE cdek_shipments SET shipment_id=:shipment,cdek_number=COALESCE(:tracking,cdek_number),
                    status=:status,version=version+1,updated_at=clock_timestamp()
                WHERE {_SCOPE} RETURNING *
            """),
                    {**key, "shipment": shipment, "tracking": tracking, "status": status},
                )
                .mappings()
                .one()
            )
            return _public(session, updated)

    def cancel(self, *, tenant_id: str, user_id: int, order_id: str) -> Shipment:
        key = {"tenant": tenant_id, "order": order_id}
        with _authorized(key, user_id) as session:
            row = _require_record(session, key, lock=True)
            provider = _saved_provider(session, key)
            policy = _policy(provider)
            if row["cancel_requested"] or policy.cancellation_complete(row["status"]):
                return _public(session, row)
            _assert(
                policy.can_cancel(row["status"], row["shipment_id"]),
                "shipment_not_cancellable",
            )
            client = self._resolve(
                session, key, provider, row["profile_hash"], version=row["profile_version"]
            ).client
            reserved = (
                session.execute(
                    text(f"""
                UPDATE cdek_shipments SET cancel_requested=true,version=version+1,updated_at=clock_timestamp()
                WHERE {_SCOPE} RETURNING *
            """),
                    key,
                )
                .mappings()
                .one()
            )
        result = _call(client.cancel_shipment, **_reference(reserved))
        return self._record(key, user_id, reserved, result, provider)

    def label(
        self,
        *,
        tenant_id: str,
        user_id: int,
        order_id: str,
        consume: Callable[[bytes], None],
        mode: Literal["request", "read", "auto"] = "auto",
    ) -> bool:
        """Send a verified, sensitive PDF to a trusted sink. Public result is readiness only."""
        key = {"tenant": tenant_id, "order": order_id}
        with _authorized(key, user_id) as session:
            row = _require_record(session, key, lock=True)
            provider = _saved_provider(session, key)
            _assert(
                _policy(provider).can_label(row["status"], row["shipment_id"], row["cdek_number"],
                                    cancel_requested=row["cancel_requested"]),
                "shipment_label_unavailable",
            )
            client = self._resolve(
                session, key, provider, row["profile_hash"], version=row["profile_version"]
            ).client
            if not row["label_requested"]:
                _assert(mode != "read", "shipment_label_not_requested")
                session.execute(
                    text(f"""
                    UPDATE cdek_shipments SET label_requested=true,updated_at=clock_timestamp() WHERE {_SCOPE}
                """),
                    key,
                )
            elif not row["label_id"]:
                raise ShipmentError("shipment_label_unconfirmed")
            elif mode == "request":
                return False
        arguments = _reference(row)
        if not row["label_id"]:
            label_id = _uuid(_call(client.request_label, **arguments))
            with _authorized(key, user_id) as session:
                session.execute(
                    text(f"""
                    UPDATE cdek_shipments SET label_id=:label,updated_at=clock_timestamp()
                    WHERE {_SCOPE} AND dispatch_id=:dispatch AND label_id IS NULL
                """),
                    {**key, "dispatch": row["dispatch_id"], "label": label_id},
                )
            return False
        pdf = _call(client.fetch_label, **arguments, label_id=str(row["label_id"]))
        if pdf is None:
            return False
        _assert(
            isinstance(pdf, bytes)
            and pdf.startswith(b"%PDF-")
            and pdf.rstrip().endswith(b"%%EOF")
            and len(pdf) <= 8 * 1024 * 1024,
            "shipment_invalid_pdf",
        )
        with _authorized(key, user_id) as session:
            live = _require_record(session, key, lock=True)
            _assert(
                live["label_id"] == row["label_id"]
                and live["dispatch_id"] == row["dispatch_id"]
                and _saved_provider(session, key) == provider
                and _policy(provider).can_label(live["status"], live["shipment_id"], live["cdek_number"],
                                        cancel_requested=live["cancel_requested"]),
                "shipment_label_unavailable",
            )
            try:
                consume(pdf)
            except Exception:  # noqa: BLE001 - the sink receives a private document
                failure = ShipmentError("shipment_label_delivery_failed")
            else:
                return True
            raise failure
