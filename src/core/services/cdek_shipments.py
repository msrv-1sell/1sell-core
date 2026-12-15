"""Merchant-initiated test shipments. No network calls inside DB transactions."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Protocol
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..db import session_scope
from .cdek_dispatch import unseal
from .checkout_shipping import cdek_signing_key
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


_TERMINAL = {"REMOVED", "DELETED", "DELIVERED"}
_STATES = _TERMINAL | {
    "UNKNOWN",
    "PENDING",
    "ACCEPTED",
    "CREATED",
    "CANCEL_PENDING",
    "RECEIVED_AT_SENDER_WAREHOUSE",
    "READY_FOR_SHIPMENT_IN_SENDER_CITY",
    "RETURNED_TO_SENDER_CITY_WAREHOUSE",
    "TAKEN_BY_TRANSPORTER_FROM_SENDER_CITY",
    "SENT_TO_TRANSIT_CITY",
    "ACCEPTED_IN_TRANSIT_CITY",
    "ACCEPTED_AT_TRANSIT_WAREHOUSE",
    "RETURNED_TO_TRANSIT_WAREHOUSE",
    "READY_FOR_SHIPMENT_IN_TRANSIT_CITY",
    "TAKEN_BY_TRANSPORTER_FROM_TRANSIT_CITY",
    "SENT_TO_RECIPIENT_CITY",
    "ARRIVED_AT_RECIPIENT_CITY",
    "ACCEPTED_AT_RECIPIENT_CITY_WAREHOUSE",
    "ACCEPTED_AT_PICK_UP_POINT",
    "TAKEN_BY_COURIER",
    "RETURNED_TO_RECIPIENT_CITY_WAREHOUSE",
    "NOT_DELIVERED",
}
_SCOPE = "tenant_id=:tenant AND order_id=:order"
_INVALID = "shipment_snapshot_invalid"


def _public(session, row) -> Shipment:
    # A refund never automatically cancels a shipment or blocks its reconciliation.
    review = row["status"] not in _TERMINAL and session.scalar(
        text("""
        SELECT EXISTS (
            SELECT FROM payments p JOIN payment_refunds r ON r.payment_id=p.id
            WHERE p.tenant_id=:tenant AND p.order_id=:order AND r.status <> 'failed'
        )
    """),
        {"tenant": row["tenant_id"], "order": row["order_id"]},
    )
    if row["status"] not in _STATES:
        raise ShipmentError("shipment_status_invalid")
    return Shipment(
        row["status"], row["cdek_number"], row["cancel_requested"], row["label_requested"], review
    )


def _assert(condition, code=_INVALID):
    if not condition:
        raise ShipmentError(code)


def _clean(value, length=255):
    _assert(isinstance(value, str) and value.isprintable() and 0 < len(value.strip()) <= length)
    return value.strip()


def _positive(value):
    _assert(type(value) is int and 0 < value <= 2_147_483_647)
    return value


def _point(value):
    _assert(isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value))
    return value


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
    order = (
        session.execute(
            text("""
        SELECT o.total, d.shipping, p.id AS payment_id
        FROM agent_stock_reservations r
        JOIN orders o ON o.id=r.order_id AND o.tenant_id=r.tenant_id
        JOIN payments p ON p.tenant_id=r.tenant_id AND p.order_id=r.order_id AND p.id=r.payment_id
        JOIN order_deliveries d ON d.tenant_id=o.tenant_id AND d.order_id=o.id
        WHERE o.id=:order AND o.tenant_id=:tenant AND o.channel='web' AND o.status IN ('paid','packed')
          AND r.state='consumed' AND p.status='succeeded' AND p.provider='yookassa-test'
          AND r.payment_provider=p.provider AND r.payment_amount=p.amount AND r.currency=p.currency
          AND p.currency='RUB' AND p.amount=o.total AND p.amount>0 AND NULLIF(p.provider_intent_id,'') IS NOT NULL
        FOR UPDATE OF p,o,r,d
    """),
            key,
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
    _assert(
        isinstance(shipping, dict)
        and shipping.get("provider") == "cdek"
        and shipping.get("method") == "carrier"
        and shipping.get("currency") == "RUB"
    )
    try:
        dispatch = unseal(cdek_signing_key(), key["tenant"], key["order"], shipping)
    except ValueError:
        dispatch = None
    _assert(isinstance(dispatch, dict), "shipment_snapshot_missing")
    fingerprint = dispatch.get("profile_hash")
    _assert(isinstance(fingerprint, str) and re.fullmatch("[0-9a-f]{64}", fingerprint))
    fee = shipping.get("fee")
    _assert(isinstance(fee, str) and re.fullmatch(r"[0-9]{1,10}\.[0-9]{2}", fee))
    tariff = _positive(shipping.get("tariff_code"))
    _assert(tariff in {136, 137, 138, 139})
    phone = dispatch.get("recipient_phone")
    _assert(isinstance(phone, str) and re.fullmatch(r"\+[1-9][0-9]{7,14}", phone))
    expense = {
        "tariff_code": tariff,
        "origin_city_code": _positive(dispatch.get("origin_city_code")),
        "destination_city_code": _positive(shipping.get("city_code")),
    }
    request = {
        **expense,
        "recipient_name": _clean(dispatch.get("recipient_name")),
        "recipient_phone": phone,
    }
    if tariff in {136, 137}:
        request["shipment_point"] = _point(dispatch.get("shipment_point"))
    else:
        request["origin_address"] = _clean(dispatch.get("origin_address"))
    if tariff in {136, 138}:
        request["delivery_point"] = _point(shipping.get("pickup_point_code"))
    else:
        _assert(not shipping.get("pickup_point_code"))
        request["destination_address"] = _clean(dispatch.get("destination_address"))
    lines = session.execute(
        text(f"""
        SELECT offer_id, qty, price FROM order_items WHERE {_SCOPE} ORDER BY id FOR SHARE
    """),
        key,
    )
    prices = {}
    expected = Counter()
    for offer, qty, price in lines:
        _assert(qty == int(qty) and 0 < qty <= 100 and price is not None and price > 0)
        _assert(prices.setdefault(offer, price) == price)
        expected[offer] += int(qty)
    packages = dispatch.get("packages")
    _assert(isinstance(packages, list) and 1 <= len(packages) <= 100)
    request["packages"] = []
    expense.update(fee=fee, currency="RUB", total=f"{order['total']:.2f}", packages=[])
    total = Decimal(fee)
    for parcel in packages:
        _assert(isinstance(parcel, dict))
        offer = _clean(parcel.get("offer_id"), 64)
        _assert(expected[offer] > 0)
        expected[offer] -= 1
        total += prices[offer]
        dimensions = {k: _positive(parcel.get(k)) for k in ("length", "width", "height", "weight")}
        grams = _positive(parcel.get("item_weight"))
        _assert(grams <= dimensions["weight"])
        cost = f"{prices[offer]:.2f}"
        expense["packages"].append({**dimensions, "item_weight": grams, "cost": cost})
        request["packages"].append(
            {
                **dimensions,
                "items": [
                    {
                        "ware_key": offer
                        if len(offer) <= 50
                        else "id_" + hashlib.sha256(offer.encode()).hexdigest()[:46],
                        "name": _clean(parcel.get("name")),
                        "weight": grams,
                        "amount": 1,
                        "cost": cost,
                    }
                ],
            }
        )
    _assert(not any(expected.values()) and total == order["total"])
    return fingerprint, expense, request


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
        current: Callable[[Session, str], Profile | None],
        historical: Callable[[Session, str, UUID | None, str], Profile | None],
    ):
        self.current = current
        self.historical = historical

    def _resolve(self, session, key, fingerprint, *, new=False, version=None):
        try:
            profile = (
                self.current(session, key["tenant"])
                if new
                else self.historical(session, key["tenant"], version, fingerprint)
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
            fingerprint, expense, request = _prepare(session, key)
            profile = self._resolve(session, key, fingerprint, new=True)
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
        return self._record(key, user_id, row, result)

    def reconcile(self, *, tenant_id: str, user_id: int, order_id: str) -> Shipment:
        key = {"tenant": tenant_id, "order": order_id}
        with _authorized(key, user_id) as session:
            row = _require_record(session, key)
            client = self._resolve(
                session, key, row["profile_hash"], version=row["profile_version"]
            ).client
        result = _call(client.fetch_shipment, **_reference(row))
        return self._record(key, user_id, row, result)

    def _record(self, key, user_id, previous, result):
        _assert(
            isinstance(result, dict) and result.get("order_number") == previous["dispatch_id"].hex,
            "shipment_mismatch",
        )
        status = result.get("status")
        tracking = result.get("cdek_number")
        _assert(isinstance(status, str) and status in _STATES, "shipment_status_invalid")
        _assert(
            tracking is None
            or (isinstance(tracking, str) and re.fullmatch("[0-9]{1,32}", tracking)),
            "shipment_mismatch",
        )
        shipment = _uuid(result["shipment_id"]) if result.get("shipment_id") is not None else None
        _assert(shipment or (status == "UNKNOWN" and tracking is None), "shipment_mismatch")
        with _authorized(key, user_id) as session:
            current = _require_record(session, key, lock=True)
            _assert(current["dispatch_id"] == previous["dispatch_id"], "shipment_mismatch")
            if current["version"] != previous["version"] or status == "UNKNOWN":
                return _public(session, current)
            _assert(
                current["shipment_id"] in (None, shipment)
                and (not tracking or current["cdek_number"] in (None, tracking)),
                "shipment_mismatch",
            )
            if current["status"] in _TERMINAL or (
                current["status"] not in {"UNKNOWN", "PENDING"} and status == "PENDING"
            ):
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
            if row["cancel_requested"] or row["status"] in {"REMOVED", "DELETED"}:
                return _public(session, row)
            _assert(
                row["status"] in {"CREATED", "ACCEPTED"} and row["shipment_id"],
                "shipment_not_cancellable",
            )
            client = self._resolve(
                session, key, row["profile_hash"], version=row["profile_version"]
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
        return self._record(key, user_id, reserved, result)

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
            _assert(
                row["shipment_id"]
                and row["cdek_number"]
                and not row["cancel_requested"]
                and row["status"] not in _TERMINAL,
                "shipment_label_unavailable",
            )
            client = self._resolve(
                session, key, row["profile_hash"], version=row["profile_version"]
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
                and not live["cancel_requested"]
                and live["status"] not in _TERMINAL,
                "shipment_label_unavailable",
            )
            try:
                consume(pdf)
            except Exception:  # noqa: BLE001 - the sink receives a private document
                failure = ShipmentError("shipment_label_delivery_failed")
            else:
                return True
            raise failure
