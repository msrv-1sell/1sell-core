"""Build test refund receipts from the original private receipt and immutable allocations."""

import json
from collections import defaultdict
from decimal import Decimal
from inspect import signature
from uuid import UUID

from sqlalchemy import text

from ..mw.tenant import integration_access_mode
from ..services.checkout_provider_profiles import REF_PREFIX, seller_profile
from ..services.checkout_legacy_ports import LegacyPortUnavailable, configured_pins, legacy_port, pin_for

ITEMIZED = "itemized_receipt"


def enabled(provider=None):
    if integration_access_mode() != "saas":
        return False
    try:
        if provider is not None:
            pin = pin_for("payment", provider, persisted=True)
            return pin is not None and pin.env("itemized") == "1"
        return any(pin.env("itemized") == "1" for pin in configured_pins("payment"))
    except LegacyPortUnavailable:
        return False


def original_receipt(session, payment):
    return session.execute(text("""
        SELECT receipt, registration_status, receipt_disabled FROM yookassa_payment_receipts
        WHERE tenant_id=:tenant_id AND order_id=:order_id AND payment_id=:id
    """), payment).one_or_none()


def receipt_mode(session, payment, reservation):
    snapshot = original_receipt(session, payment)
    if snapshot is not None and (snapshot.receipt is not None or snapshot.registration_status is not None):
        return "with_payment"
    if snapshot is not None and snapshot.receipt_disabled:
        return "disabled"
    ref = reservation.payment_secret_ref
    if isinstance(ref, str) and ref.startswith(REF_PREFIX):
        try:
            version = UUID(ref.removeprefix(REF_PREFIX))
        except ValueError:
            return None
        pin = pin_for("payment", payment["provider"], persisted=True)
        if pin is None:
            return None
        row = seller_profile(session, payment["tenant_id"], pin.adapter_id, version=version)
        if row and row.settings is not None and row.settings["shop_id"] == reservation.payment_shop_id:
            return "with_payment" if "receipt" in row.settings else "disabled"
    return None


def connector_accepts_receipt(connector):
    return "receipt" in signature(connector.dispatch_test_refund).parameters


def load_allocations(session, payment):
    rows = session.execute(text("""
        SELECT a.refund_id, a.lines FROM yookassa_refund_receipts a
        JOIN payment_refunds r ON r.id=a.refund_id
        WHERE a.tenant_id=:tenant_id AND r.payment_id=:id
    """), payment).all()
    return dict(rows)


def allocation_revision(session, tenant_id, refund_id):
    return session.scalar(text("""
        SELECT owner_revision FROM yookassa_refund_receipts WHERE tenant_id=:tenant AND refund_id=:refund
    """), {"tenant": tenant_id, "refund": refund_id})


def save_allocation(session, tenant_id, refund_id, owner_revision, lines):
    session.execute(text("""
        INSERT INTO yookassa_refund_receipts (tenant_id, refund_id, owner_revision, lines)
        VALUES (:tenant, :refund, :revision, CAST(:lines AS jsonb))
    """), {"tenant": tenant_id, "refund": refund_id, "revision": owner_revision, "lines": json.dumps(lines)})


def normalized_lines(requested):
    return {line.line_id: Decimal(line.quantity) for line in requested}


def available_lines(receipt, refunds, allocations, provider):
    if any(row["status"] != "failed" and row["id"] not in allocations for row in refunds):
        return [], "fiscal_refund_history_unallocated"

    used = defaultdict(Decimal)
    for row in refunds:
        if row["status"] == "failed":
            continue
        for line in allocations[row["id"]]:
            used[line["line_id"]] += Decimal(line["quantity"])

    try:
        return legacy_port("payment", provider, persisted=True).adapter.project_receipt_lines(receipt, used), None
    except ValueError as exc:
        if str(exc) != "fiscal_refund_snapshot_unavailable":
            raise
        return [], str(exc)



def allocate(lines, selected, provider):
    return legacy_port("payment", provider, persisted=True).adapter.allocate_refund(lines, selected)


def provider_receipt(session, payment, refund):
    snapshot = original_receipt(session, payment)
    saved = load_allocations(session, payment).get(refund["id"])
    return legacy_port("payment", payment["provider"], persisted=True).adapter.format_refund_receipt(
        snapshot.receipt if snapshot is not None else None, saved,
    )



def result_view(refund, lines):
    return {
        "id": refund["id"],
        "payment_id": refund["payment_id"],
        "amount": f"{refund['amount']:.2f}",
        "currency": refund["currency"],
        "status": refund["status"],
        "receipt_registration": (refund["payload"] or {}).get("receipt_registration"),
        "lines": lines or [],
    }
