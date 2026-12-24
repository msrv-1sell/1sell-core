"""Build test refund receipts from the original private receipt and immutable allocations."""

import json
import os
from collections import defaultdict
from decimal import Decimal
from inspect import signature
from uuid import UUID

from sqlalchemy import text

from ..mw.tenant import integration_access_mode
from ..services.checkout_provider_profiles import REF_PREFIX, seller_profile

ITEMIZED = "itemized_receipt"
REGISTRATION_STATES = {"pending", "succeeded", "canceled"}


def enabled():
    return integration_access_mode() == "saas" and os.getenv("YOOKASSA_TEST_ITEMIZED_REFUNDS_ENABLED") == "1"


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
        row = seller_profile(session, payment["tenant_id"], "yookassa", version=version)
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


def available_lines(receipt, refunds, allocations):
    if not receipt or not receipt.get("items") or not receipt.get("customer", {}).get("email"):
        return [], "fiscal_refund_snapshot_unavailable"
    if any(row["status"] != "failed" and row["id"] not in allocations for row in refunds):
        return [], "fiscal_refund_history_unallocated"

    used = defaultdict(Decimal)
    for row in refunds:
        if row["status"] == "failed":
            continue
        for line in allocations[row["id"]]:
            used[line["line_id"]] += Decimal(line["quantity"])

    lines = []
    for index, item in enumerate(receipt["items"]):
        line_id = f"receipt-{index}"
        quantity = Decimal(str(item["quantity"]))
        lines.append({
            "line_id": line_id,
            "kind": "delivery" if item["payment_subject"] == "service" else "item",
            "description": item["description"],
            "paid_quantity": f"{quantity:.3f}",
            "available_quantity": f"{quantity - used[line_id]:.3f}",
            "unit_amount": item["amount"]["value"],
        })
    return lines, None


def allocate(lines, selected):
    available = {line["line_id"]: line for line in lines}
    result = []
    for line_id, quantity in sorted(selected.items()):
        line = available.get(line_id)
        if (line is None or quantity > Decimal(line["available_quantity"])
                or (line["kind"] == "delivery" and quantity != 1)):
            raise ValueError("fiscal_refund_line_unavailable")
        amount = Decimal(line["unit_amount"]) * quantity
        if amount <= 0 or amount != amount.quantize(Decimal("0.01")):
            raise ValueError("fiscal_refund_invalid_amount")
        result.append({"line_id": line_id, "quantity": f"{quantity:.3f}", "amount": f"{amount:.2f}"})
    return result


def provider_receipt(session, payment, refund):
    snapshot = original_receipt(session, payment)
    saved = load_allocations(session, payment).get(refund["id"])
    if snapshot is None or not snapshot.receipt or not saved:
        raise ValueError("fiscal_refund_snapshot_unavailable")
    original = snapshot.receipt
    items = [
        {**original["items"][int(line["line_id"].removeprefix("receipt-"))],
         "quantity": float(Decimal(line["quantity"]))}
        for line in saved
    ]
    return {"customer": original["customer"], "items": items}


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
