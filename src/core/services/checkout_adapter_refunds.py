"""Exact, version-bound reservations for managed checkout refunds."""

from decimal import Decimal, ROUND_DOWN
from hashlib import sha256
from typing import Annotated
from uuid import uuid4

from pydantic import Field, StrictBool, StrictInt, StringConstraints, model_validator
from sqlalchemy import func, insert, select, text, update

from ..db import session_scope
from ..repositories.payments import PaymentsRepository, apply_payment_order_status, payment_order
from . import checkout_adapter_storage as storage, checkout_adapters as wire
from . import checkout_fiscal as fiscal

REFUNDS = "checkout_adapter_refunds"
RECEIPTS = "checkout_adapter_receipt_events"
TERMINAL = {"succeeded", "failed"}
Qty = Annotated[str, StringConstraints(pattern=r"^(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{0,2}[1-9])?$")]


class Selection(wire.Wire):
    line_id: Annotated[str, StringConstraints(pattern=r"^(?:item-[1-9][0-9]{0,18}|delivery)$")]
    quantity: Qty | None = None
    minor_units: Annotated[StrictInt, Field(gt=0, le=999_999_999_999)] | None = None

    @model_validator(mode="after")
    def selector(self):
        if self.line_id == "delivery":
            if (self.quantity is None) == (self.minor_units is None):
                raise ValueError("Select delivery by money")
        elif self.quantity is None or self.minor_units is not None:
            raise ValueError("Select item by quantity")
        return self


class RefundRequest(wire.Wire):
    full: StrictBool = False
    lines: list[Selection] = Field(default_factory=list, max_length=101)

    @model_validator(mode="after")
    def mode(self):
        if self.full == bool(self.lines) or len({line.line_id for line in self.lines}) != len(self.lines):
            raise ValueError("Invalid refund selection")
        return self


def _minor(value, places):
    return wire.minor_amount(value, places)


def _display(minor, places):
    return format(Decimal(minor).scaleb(-places), f".{places}f")


def _quantity(value):
    return format(value.normalize(), "f")


def basis(session, tenant, order_id, total, places):
    items = storage.table(session, "order_items")
    deliveries = storage.table(session, "order_deliveries")
    rows = session.execute(select(items.c.id, items.c.qty, items.c.price).where(items.c.tenant_id == tenant,
                           items.c.order_id == order_id).order_by(items.c.id)).all()
    delivery = session.scalar(select(deliveries.c.shipping).where(deliveries.c.tenant_id == tenant, deliveries.c.order_id == order_id))
    try:
        lines = [{"line_id":f"item-{row.id}","quantity":_quantity(row.qty),"minor_amount":_minor(row.qty*row.price, places)} for row in rows]
        if delivery and (fee := Decimal(delivery.get("fee", "0"))) > 0:
            lines.append({"line_id":"delivery","quantity":"1","minor_amount":_minor(fee, places)})
        if not lines or any(line["minor_amount"] < 0 for line in lines) or sum(line["minor_amount"] for line in lines) != _minor(total, places):
            raise ValueError("Unreconciled source rows")
    except (ValueError, TypeError, ArithmeticError):
        # A paid order can exist without an item-level accounting basis for automatic refunds.
        return None
    return {"scale":places,"lines":lines}


def receipt_status(session, tenant, kind, identity):
    table = storage.table(session, RECEIPTS)
    return session.scalar(select(table.c.status).where(table.c.tenant_id == tenant, table.c.kind == kind,
                                                        table.c.operation_id == identity).order_by(table.c.id.desc()).limit(1))


def record_receipt(session, tenant, kind, identity, status):
    if status is None:
        return
    previous = receipt_status(session, tenant, kind, identity)
    if previous != status and previous not in {"succeeded", "cancelled"}:
        session.execute(insert(storage.table(session, RECEIPTS)).values(tenant_id=tenant, kind=kind,
                                                                        operation_id=identity, status=status))


def adapter_allocations(lines):
    result = []
    for line in lines:
        if not line["minor_amount"]:
            continue
        item = {"line_id": line["line_id"], "minor_units": line["minor_amount"],
                "kind": "delivery" if line["line_id"] == "delivery" else "item"}
        if item["kind"] == "item":
            quantity = Decimal(line["quantity"])
            if quantity < 1 or quantity != quantity.to_integral_value():
                raise wire.AdapterError("checkout_refund_quantity_unsupported")
            item["quantity"] = int(quantity)
        result.append(item)
    return result


def view(row, payment, receipt):
    places = payment["refund_basis"]["scale"]
    return {"refund_id":row["id"],"amount":_display(row["minor_amount"],places),"currency":payment["request"]["currency"],
            "status":(row["result"] or {}).get("status","pending"),"receipt_status":receipt,
            "money":wire.client_money(payment["request"]["currency"], row["minor_amount"], places),
            "dispatch_state": (row["result"] or {}).get("dispatch_state", "recorded"),
            **({"block_reason": row["result"]["block_reason"]} if (row["result"] or {}).get("block_reason") else {}),
            "lines":[{"line_id":line["line_id"],"quantity":line["quantity"],"amount":_display(line["minor_amount"],places),
                      "minor_units":line["minor_amount"],
                      "money":wire.client_money(payment["request"]["currency"], line["minor_amount"], places)}
                     for line in row["allocations"]]}


def records(session, tenant, payment):
    table = storage.table(session, REFUNDS)
    return session.execute(select(table).where(table.c.tenant_id == tenant, table.c.payment_id == payment["id"])
                           .order_by(table.c.created_at, table.c.id)).mappings().all()


def remainder(data, existing):
    free = {line["line_id"]: [Decimal(line["quantity"]), line["minor_amount"]] for line in data["lines"]}
    for row in existing:
        if (row["result"] or {}).get("status") == "failed":
            continue
        for item in row["allocations"]:
            quantity, minor = free[item["line_id"]]
            free[item["line_id"]] = [quantity - Decimal(item["quantity"]), minor - item["minor_amount"]]
    return free


def buyer_projection(session, tenant, payment):
    if payment["refund_basis"] is None:
        return {"refund_summary": None, "refunds": []}
    table = storage.table(session, REFUNDS)
    receipts = storage.table(session, RECEIPTS)
    current_receipt = select(receipts.c.status).where(receipts.c.tenant_id == tenant, receipts.c.kind == "refund",
                       receipts.c.operation_id == table.c.id).order_by(receipts.c.id.desc()).limit(1).scalar_subquery()
    rows = session.execute(select(table.c.id, table.c.result, table.c.minor_amount, current_receipt.label("receipt"))
                           .where(table.c.tenant_id == tenant, table.c.payment_id == payment["id"])
                           .order_by(table.c.created_at, table.c.id)).all()
    places = payment["refund_basis"]["scale"]
    currency = payment["request"]["currency"]
    totals = {"succeeded": 0, "pending": 0}
    history = []
    for row in rows:
        status = (row.result or {}).get("status", "pending")
        if status in totals:
            totals[status] += row.minor_amount
        history.append({"refund_id": row.id, "money": wire.client_money(currency, row.minor_amount, places),
                        "status": status, "receipt_status": row.receipt})
    return {"refund_summary": {"currency": currency, "refunded_amount": _display(totals["succeeded"], places),
                               "pending_amount": _display(totals["pending"], places)}, "refunds": history}


def _payment(session, tenant, order_id, *, locked=False):
    order = storage.operation(session, tenant, "payment", order_id, locked=locked)
    if order is None:
        raise wire.AdapterError("checkout_refund_not_found")
    if order["refund_basis"] is None or (order["result"] or {}).get("status") != "succeeded":
        raise wire.AdapterError("checkout_refund_basis_conflict")
    return order


def options(session, tenant, order_id):
    payment = _payment(session, tenant, order_id)
    rows = records(session, tenant, payment)
    free = remainder(payment["refund_basis"], rows)
    places = payment["refund_basis"]["scale"]
    profile = storage.profiles(session, tenant, payment["profile_id"], payment["profile_version"])
    capabilities = set()
    if profile is not None:
        try:
            _, manifest = wire.installed("payment", profile["adapter_id"], profile["adapter_version"])
            capabilities = set(manifest.capabilities)
        except wire.AdapterError:
            pass
    allowed = sum(v[1] for v in free.values()) > 0 and "payment.refund" in capabilities
    return {"currency":payment["request"]["currency"],"remaining_amount":_display(sum(v[1] for v in free.values()),places),
            "remaining_money":wire.client_money(payment["request"]["currency"], sum(v[1] for v in free.values()), places),
            "can_full_refund": allowed,
            "can_partial_refund": allowed and bool(wire.PARTIAL_REFUND.intersection(capabilities)),
            "payment_receipt_status":receipt_status(session, tenant, "payment", payment["id"]),
            "available_lines":[{"line_id":name,"quantity":_quantity(qty),"amount":_display(minor,places),"minor_units":minor}
                               for name,(qty,minor) in free.items()],
            "refunds":[view(row,payment,receipt_status(session,tenant,"refund",row["id"])) for row in rows]}


def release_stale_queued(session, tenant, *, payment_id=None):
    """Cancel only allocations whose external dispatch was never claimed."""
    parameters = {"tenant": tenant, "payment_id": payment_id}
    released = session.execute(text("""
        UPDATE checkout_adapter_refunds AS r
        SET result=jsonb_build_object('status', 'failed', 'block_reason',
            CASE WHEN owner.revision::text IS DISTINCT FROM r.selection->>'owner_revision'
                 THEN 'checkout_refund_owner_changed' ELSE 'checkout_refund_queue_expired' END)
        FROM saas_connector_owner_revisions AS owner
        WHERE owner.tenant_id=:tenant AND r.tenant_id=owner.tenant_id
          AND (CAST(:payment_id AS uuid) IS NULL OR r.payment_id=:payment_id)
          AND r.result->>'dispatch_state'='queued'
          AND (owner.revision::text IS DISTINCT FROM r.selection->>'owner_revision'
               OR r.created_at <= clock_timestamp() - interval '15 minutes')
        RETURNING r.id
    """), parameters).scalars()
    identities = list(released)
    if identities:
        repo = PaymentsRepository(session)
        for identity in identities:
            repo.update_refund(str(identity), status="failed")
            if fiscal.enabled() and (document := fiscal.refund_document(session, tenant, identity)) is not None:
                fiscal.observe(session, document, None, close=True)
    return len(identities)


def reserve(session, tenant, order_id, actor, key, selection, owner_revision):
    payment = _payment(session, tenant, order_id, locked=True)
    fiscal_mode = payment["request"].get("fiscal_mode")
    if fiscal_mode and not fiscal.enabled():
        raise wire.AdapterError("checkout_fiscal_unavailable")
    stored = {"full":selection.full,"lines":sorted((line.model_dump(exclude_none=True) for line in selection.lines),key=lambda d:d["line_id"])}
    digest = sha256(key.encode()).hexdigest()
    release_stale_queued(session, tenant, payment_id=payment["id"])
    existing = records(session, tenant, payment)
    prior = next((row for row in existing if row["key_hash"] == digest), None)
    if prior is not None:
        if {k:v for k,v in prior["selection"].items() if k != "owner_revision"} != stored:
            raise wire.AdapterError("checkout_refund_idempotency_conflict")
        can_claim = ((prior["result"] or {}).get("dispatch_state") == "queued"
                     and prior["selection"].get("owner_revision") == owner_revision and prior["actor_id"] == actor)
        return payment, prior, can_claim
    profile = storage.profiles(session, tenant, payment["profile_id"], payment["profile_version"])
    if profile is None:
        raise wire.AdapterError("checkout_refund_adapter_unavailable")
    _, manifest = wire.installed("payment", profile["adapter_id"], profile["adapter_version"])
    if ("payment.refund" not in manifest.capabilities
            or not selection.full and not wire.PARTIAL_REFUND.intersection(manifest.capabilities)):
        raise wire.AdapterError("checkout_refund_adapter_unavailable")
    storage.context(profile)
    data = payment["refund_basis"]
    free = remainder(data, existing)
    original = {line["line_id"]:line for line in data["lines"]}
    requested = ({key: (qty, None) for key, (qty, amount) in free.items() if qty > 0 or amount > 0}
                 if selection.full else {line.line_id: (Decimal(line.quantity) if line.quantity else None,
                                                        line.minor_units) for line in selection.lines})
    allocations = []
    for line, (qty, explicit_minor) in sorted(requested.items()):
        if line not in free:
            raise wire.AdapterError("checkout_refund_remaining_conflict")
        remaining_qty, remaining_amount = free[line]
        if line == "delivery" and (explicit_minor is not None or selection.full):
            portion = remaining_amount if explicit_minor is None else explicit_minor
            if not 0 < portion <= remaining_amount:
                raise wire.AdapterError("checkout_refund_remaining_conflict")
            qty = remaining_qty if portion == remaining_amount else Decimal(0)
        else:
            if line == "delivery" and "payment.minor-units" in manifest.capabilities:
                raise wire.AdapterError("checkout_refund_delivery_money_required")
            if qty is None or not 0 < qty <= remaining_qty:
                raise wire.AdapterError("checkout_refund_remaining_conflict")
            portion = (remaining_amount if qty == remaining_qty else min(remaining_amount, int(
                (Decimal(original[line]["minor_amount"]) * qty / Decimal(original[line]["quantity"])).to_integral_value(rounding=ROUND_DOWN))))
        allocations.append({"line_id":line,"quantity":_quantity(qty),"minor_amount":portion})
    amount = sum(line["minor_amount"] for line in allocations)
    if not 0 < amount <= sum(v[1] for v in free.values()):
        raise wire.AdapterError("checkout_refund_remaining_conflict")
    if "payment.minor-units" in manifest.capabilities:
        adapter_allocations(allocations)
    identity = uuid4()
    table = storage.table(session, REFUNDS)
    created = session.execute(insert(table).values(id=identity,tenant_id=tenant,payment_id=payment["id"],key_hash=digest,
                              actor_id=actor,selection={**stored, "owner_revision": owner_revision},allocations=allocations,minor_amount=amount,
                              result={"dispatch_state": "queued"}).returning(table)).mappings().one()
    PaymentsRepository(session).create_refund(str(identity),str(payment["id"]),Decimal(_display(amount,data["scale"])),
                                              payment["request"]["currency"],"pending",{})
    if fiscal_mode:
        fiscal.reserve_refund(session, payment, created)
    return payment, created, True


def claim(session, refund):
    table = storage.table(session, REFUNDS)
    claimed = session.execute(update(table).where(table.c.tenant_id == refund["tenant_id"], table.c.id == refund["id"],
                           table.c.result["dispatch_state"].as_string() == "queued",
                           table.c.created_at > func.clock_timestamp() - text("interval '15 minutes'"))
                           .values(result={"dispatch_state": "in_flight"})).rowcount == 1
    if claimed and fiscal.enabled():
        document = fiscal.refund_document(session, refund["tenant_id"], refund["id"])
        if document is not None:
            fiscal.mark_linked_in_flight(session, document)
    return claimed


def dispatch(payment, refund, start):
    tenant, identity = refund["tenant_id"], refund["id"]
    with session_scope(tenant_id=tenant) as session:
        old_receipt = receipt_status(session,tenant,"refund",identity)
        if (refund["result"] or {}).get("dispatch_state") == "queued" and not start:
            return view(refund, payment, old_receipt)
        profile = storage.profiles(session, tenant, payment["profile_id"], payment["profile_version"])
        if profile is None:
            raise wire.AdapterError("checkout_refund_adapter_unavailable")
        adapter, manifest = wire.installed("payment", profile["adapter_id"], profile["adapter_version"])
        context = storage.context(profile)
        fiscal_mode = payment["request"].get("fiscal_mode")
        if fiscal_mode and not fiscal.enabled():
            return view(refund, payment, old_receipt)
        document = fiscal.refund_document(session, tenant, identity) if fiscal_mode else None
    previous = refund["result"] or {}
    if previous.get("status") in TERMINAL and (
        not fiscal.needs_observation(document) if fiscal_mode else (
            old_receipt in {"succeeded", "cancelled"} or "payment.receipt" not in manifest.capabilities
        )
    ):
        return view(refund,payment,old_receipt)
    initial = view(refund,payment,old_receipt)
    request = {"operation_id":str(identity),"payment_operation_id":str(payment["id"]),
               "payment_external_id":payment["result"]["external_id"],"order_id":payment["order_id"],
               "amount":initial["amount"],"currency":initial["currency"],"lines":initial["lines"],
               "external_id":previous.get("external_id")}
    try:
        if fiscal_mode and document is None:
            return initial
        adapter_request = request
        if "payment.minor-units" in manifest.capabilities:
            adapter_request = {k:v for k,v in request.items() if k not in {"amount", "currency", "lines"}}
            adapter_request["money"] = wire.money_view(initial["currency"], refund["minor_amount"])
            adapter_request["payment_amount"] = payment["request"]["amount"]
            adapter_request["allocations"] = adapter_allocations(refund["allocations"])
        if document is not None:
            if start:
                with session_scope(tenant_id=tenant) as session:
                    parent = fiscal.payment_document(session, tenant, payment["id"])
                    adapter_request["fiscal"] = fiscal.fiscal_input(session, document, refund["allocations"], parent)
            else:
                adapter_request.update(fiscal.lookup_identity(document))
        operation = adapter.start_refund if start else adapter.lookup_refund
        raw = fiscal.call_adapter(operation, context, adapter_request) if document is not None else operation(context, adapter_request)
        reported = None
        if document is not None:
            raw, reported = fiscal.split_observation(raw)
        response = wire.payment_wire_result(
            raw, wire.RefundResult, adapter_request, payment["refund_basis"]["scale"],
        )
    except Exception:
        return initial
    if response.amount != request["amount"] or response.currency != request["currency"]:
        return initial
    if response.status == "succeeded" and response.external_id is None:
        return initial
    with session_scope(tenant_id=tenant) as session:
        payment_order(session, payment["order_id"], lock=True)
        payment_operation = storage.operation(session, tenant, "payment", payment["order_id"], locked=True)
        if payment_operation is None or payment_operation["id"] != payment["id"]:
            raise wire.AdapterError("checkout_refund_not_found")
        table = storage.table(session, REFUNDS)
        current = session.execute(select(table).where(table.c.tenant_id == tenant, table.c.id == identity).with_for_update()).mappings().one()
        monetary = current["result"] or {}
        if response.status == "unknown":
            if document is not None:
                fiscal.observe(session, document, reported)
            return view(current, payment, receipt_status(session, tenant, "refund", identity))
        if (monetary.get("external_id") and monetary["external_id"] != response.external_id
                or monetary.get("status") in TERMINAL and monetary["status"] != response.status):
            return view(current,payment,receipt_status(session,tenant,"refund",identity))
        if monetary.get("status") not in TERMINAL:
            monetary = response.model_dump(exclude={"receipt_status"},exclude_none=True)
            session.execute(update(table).where(table.c.id == identity,table.c.tenant_id == tenant).values(result=monetary))
            repo = PaymentsRepository(session)
            paid = repo.get_by_id(str(payment["id"]), lock=True)
            if paid is None or paid["tenant_id"] != tenant or paid["order_id"] != payment["order_id"]:
                raise wire.AdapterError("checkout_refund_not_found")
            repo.update_refund(str(identity), status=response.status, provider_refund_id=response.external_id)
            if response.status == "succeeded" and paid["status"] == "succeeded":
                total = sum(row["amount"] for row in repo.list_refunds_for_payment(paid["id"])
                            if row["status"] == "succeeded")
                if total == paid["amount"]:
                    repo.update_intent(paid["id"], status="refunded", next_action={})
                    apply_payment_order_status(session, paid["order_id"], "refunded")
        if "payment.receipt" in manifest.capabilities:
            record_receipt(session,tenant,"refund",identity,response.receipt_status)
        if document is not None:
            fiscal.observe(session, document, reported, close=response.status == "failed")
        return view({**current,"result":monetary},payment,receipt_status(session,tenant,"refund",identity))
