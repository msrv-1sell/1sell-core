"""Private fiscal snapshots for the neutral checkout adapter contract."""

import json
import logging
import os
import re
from contextvars import ContextVar
from decimal import Decimal
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from sqlalchemy import insert, null, select, update

from ..db import session_scope
from . import checkout_adapter_storage as storage, checkout_adapters as wire

ACCEPTANCES = "checkout_fiscal_acceptances"
DOCUMENTS = "checkout_fiscal_documents"
_private_transport = ContextVar("checkout_fiscal_private_transport", default=False)


def _transport_log_allowed(_record):
    return not _private_transport.get()


for _name in (
    "httpx", "httpx2", "httpcore", "httpcore.connection", "httpcore.connection_pool",
    "httpcore.http11", "httpcore.http2", "httpcore.proxy", "httpcore.socks_proxy",
):
    logging.getLogger(_name).addFilter(_transport_log_allowed)


def call_adapter(method, context, request):
    # HTTP client diagnostics can include private receipt IDs and headers.
    token = _private_transport.set(True)
    try:
        return method(context, request)
    finally:
        _private_transport.reset(token)


def enabled():
    return wire.enabled() and os.getenv("CHECKOUT_ADAPTER_FISCAL_V1") == "1"


def policy(adapter, manifest, settings):
    if wire.FISCAL_DOCUMENTS not in manifest.capabilities:
        return None
    try:
        result = wire.FiscalPolicy.model_validate(adapter.fiscal_policy(settings))
    except Exception:
        raise wire.AdapterError("checkout_fiscal_policy_invalid") from None
    if result.mode == "prepayment_and_settlement" and wire.FISCAL_SETTLEMENT not in manifest.capabilities:
        raise wire.AdapterError("checkout_fiscal_policy_invalid")
    return result.model_dump()


def _items(session, tenant, order_id, *, titles=False):
    items = storage.table(session, "order_items")
    columns = [items.c.id, items.c.offer_id, items.c.qty, items.c.price]
    source = items
    if titles:
        offers = storage.table(session, "offers")
        products = storage.table(session, "products")
        source = items.join(offers, items.c.offer_id == offers.c.id).join(
            products, (offers.c.product_id == products.c.id) & (products.c.tenant_id == tenant),
        )
        columns.append(products.c.title)
    return session.execute(select(*columns).select_from(source).where(
        items.c.tenant_id == tenant, items.c.order_id == order_id,
    ).order_by(items.c.id)).all()


def _signature(rows):
    return [{"id": row.id, "offer_id": row.offer_id, "quantity": format(row.qty.normalize(), "f"),
             "price": format(row.price.normalize(), "f")} for row in rows]


def record_acceptance(session, tenant, order_id, terms_version, total, currency, shipping):
    if not enabled():
        return
    rows = _items(session, tenant, order_id, titles=True)
    titles = {f"item-{row.id}": (row.title or "").strip() for row in rows}
    titles["delivery"] = "Delivery"
    basis = {
        "terms_version": terms_version, "amount": str(total), "currency": currency,
        "items": _signature(rows), "titles": titles, "delivery_fee": str((shipping or {}).get("fee", "0")),
    }
    session.execute(insert(storage.table(session, ACCEPTANCES)).values(tenant_id=tenant, order_id=order_id, basis=basis))


def _accepted(session, tenant, order_id):
    table = storage.table(session, ACCEPTANCES)
    return session.scalar(select(table.c.basis).where(table.c.tenant_id == tenant, table.c.order_id == order_id))


def _exact_acceptance(session, tenant, order, currency):
    from ..api.sale_terms import SaleTermsRepository

    accepted = _accepted(session, tenant, order["id"])
    journal = SaleTermsRepository(session, tenant).find(order_id=order["id"])
    if accepted is None or journal is None or journal.version != accepted["terms_version"]:
        raise wire.AdapterError("checkout_fiscal_snapshot_unavailable")
    deliveries = storage.table(session, "order_deliveries")
    shipping = session.scalar(select(deliveries.c.shipping).where(
        deliveries.c.tenant_id == tenant, deliveries.c.order_id == order["id"],
    ))
    if (accepted["currency"] != currency or Decimal(accepted["amount"]) != order["total"]
            or Decimal(accepted["delivery_fee"]) != Decimal((shipping or {}).get("fee", "0"))
            or accepted["items"] != _signature(_items(session, tenant, order["id"]))):
        raise wire.AdapterError("checkout_fiscal_order_changed")
    return accepted


def _recipient(session, order):
    email = order["guest_email"]
    if order["user_id"] is not None:
        users = storage.table(session, "users")
        email = session.scalar(select(users.c.email).where(
            users.c.id == order["user_id"], users.c.is_confirmed.is_(True),
        ))
    if (not isinstance(email, str) or not email.isprintable()
            or re.fullmatch(r"[^\s@]{1,64}@[^\s@]{1,189}", email) is None):
        raise wire.AdapterError("checkout_fiscal_recipient_required")
    return email


def _recipient_scope(tenant, payment_id, order_id):
    return json.dumps(["checkout-fiscal/v1", tenant, str(payment_id), order_id]).encode()


def _seal_recipient(tenant, payment_id, order_id, email):
    nonce = os.urandom(12)
    return nonce + storage._encryption().encrypt(nonce, email.encode(), _recipient_scope(tenant, payment_id, order_id))


def _open_recipient(doc):
    value = bytes(doc["recipient"])
    try:
        return storage._encryption().decrypt(
            value[:12], value[12:], _recipient_scope(doc["tenant_id"], doc["payment_id"], doc["order_id"]),
        ).decode()
    except (ValueError, InvalidTag):
        raise wire.AdapterError("checkout_fiscal_snapshot_unavailable") from None


def _lines(accepted, allocations, places, amount):
    rows = []
    for line in allocations:
        if not line["minor_amount"]:
            continue
        delivery = line["line_id"] == "delivery"
        qty = Decimal(1) if delivery else Decimal(line["quantity"])
        title = accepted["titles"].get(line["line_id"])
        price = Decimal(line["minor_amount"]) / qty if qty > 0 else Decimal(-1)
        if not title or not title.isprintable() or len(title) > 128 or price <= 0 or price != price.to_integral_value():
            raise wire.AdapterError("checkout_fiscal_lines_conflict")
        rows.append({"kind": "delivery" if delivery else "item", "description": title,
                     "quantity": format(qty.normalize(), "f"),
                     "unit_amount": format(price.scaleb(-places), f".{places}f")})
    if not 1 <= len(rows) <= 80 or sum(line["minor_amount"] for line in allocations) != amount:
        raise wire.AdapterError("checkout_fiscal_lines_conflict")
    return rows


def _add_document(session, payment, purpose, money, *, dispatch="linked", refund_id=None,
                  recipient=None, allocations=None):
    table = storage.table(session, DOCUMENTS)
    return session.execute(insert(table).values(
        id=uuid4(), tenant_id=payment["tenant_id"], order_id=payment["order_id"], payment_id=payment["id"],
        refund_id=refund_id, purpose=purpose, currency=money["currency"], minor_units=money["minor_units"],
        scale=money["scale"], dispatch=dispatch, recipient=recipient,
        allocations=null() if allocations is None else allocations,
        observe_delivery=payment["request"].get("observe_fiscal_delivery", False),
    ).returning(table)).mappings().one()


def reserve_payment(session, payment, order, policy_value):
    accepted = _exact_acceptance(session, payment["tenant_id"], order, payment["request"]["currency"])
    basis = payment["refund_basis"]
    currency = payment["request"]["currency"]
    if basis is None:
        raise wire.AdapterError("checkout_fiscal_snapshot_unavailable")
    places = basis["scale"]
    amount = wire.minor_amount(order["total"], places)
    _lines(accepted, basis["lines"], places, amount)
    email = _seal_recipient(payment["tenant_id"], payment["id"], order["id"], _recipient(session, order))
    purpose = "prepayment" if policy_value["mode"] == "prepayment_and_settlement" else "sale"
    return _add_document(session, payment, purpose, wire.client_money(currency, amount, places), recipient=email)


def payment_document(session, tenant, payment_id):
    table = storage.table(session, DOCUMENTS)
    return session.execute(select(table).where(table.c.tenant_id == tenant, table.c.payment_id == payment_id,
                                               table.c.purpose.in_(("sale", "prepayment")))).mappings().one_or_none()


def refund_document(session, tenant, refund_id):
    table = storage.table(session, DOCUMENTS)
    return session.execute(select(table).where(table.c.tenant_id == tenant, table.c.refund_id == refund_id)).mappings().one_or_none()


def projection_money(doc):
    return wire.client_money(doc["currency"], doc["minor_units"], doc["scale"])


def reserve_refund(session, payment, refund):
    parent = payment_document(session, payment["tenant_id"], payment["id"])
    if parent is None:
        raise wire.AdapterError("checkout_fiscal_snapshot_unavailable")
    accepted = _accepted(session, payment["tenant_id"], payment["order_id"])
    _lines(accepted, refund["allocations"], parent["scale"], refund["minor_amount"])
    return _add_document(session, payment, "refund",
                         wire.client_money(parent["currency"], refund["minor_amount"], parent["scale"]),
                         refund_id=refund["id"])


def fiscal_input(session, doc, allocations, parent=None):
    initial = parent if parent is not None else doc
    return {"document_id": str(doc["id"]), "purpose": doc["purpose"], "email": _open_recipient(initial),
            "lines": _lines(_accepted(session, doc["tenant_id"], doc["order_id"]), allocations,
                            doc["scale"], doc["minor_units"])}


def lookup_identity(doc):
    identity = {"fiscal_document_id": str(doc["id"])}
    if doc["fiscal_external_id"] is not None:
        identity["fiscal_external_id"] = doc["fiscal_external_id"]
    return identity


def mark_linked_in_flight(session, doc):
    table = storage.table(session, DOCUMENTS)
    session.execute(update(table).where(
        table.c.tenant_id == doc["tenant_id"], table.c.id == doc["id"], table.c.dispatch == "linked",
    ).values(dispatch="in_flight"))


def check_before_dispatch(session, order, payment):
    _exact_acceptance(session, payment["tenant_id"], order, payment["request"]["currency"])


def split_observation(raw):
    monetary = dict(raw)
    value = monetary.pop("fiscal_document", None)
    if value is None:
        return monetary, None
    try:
        return monetary, wire.FiscalObservation.model_validate(value)
    except ValueError:
        return monetary, None


def _current_state(previous, reported, terminal):
    if previous in terminal or reported == "unknown":
        return previous
    return reported


def observe(session, doc, reported, *, close=False):
    if reported is None or reported.document_id != doc["id"]:
        if not close:
            return
        reported = None
    table = storage.table(session, DOCUMENTS)
    current = session.execute(select(table).where(
        table.c.tenant_id == doc["tenant_id"], table.c.id == doc["id"],
    ).with_for_update()).mappings().one()
    values = {}
    if reported is not None:
        reference = reported.fiscal_external_id
        if reference is not None and current["fiscal_external_id"] != reference:
            if current["fiscal_external_id"] is not None or session.scalar(select(table.c.id).where(
                table.c.tenant_id == doc["tenant_id"], table.c.payment_id == doc["payment_id"],
                table.c.fiscal_external_id == reference,
            )) is not None:
                return
            values["fiscal_external_id"] = reference
        values["registration"] = _current_state(current["registration"], reported.registration_status, {"registered", "failed"})
        values["delivery"] = _current_state(current["delivery"], reported.delivery_status, {"delivered", "failed"})
    if close:
        values["dispatch"] = "closed"
    if values and any(current[key] != value for key, value in values.items()):
        session.execute(update(table).where(table.c.tenant_id == doc["tenant_id"], table.c.id == doc["id"]).values(values))


def needs_observation(doc):
    return bool(doc is not None and doc["dispatch"] not in {"blocked", "closed"}
                and (doc["registration"] in {"unknown", "pending"} or
                     doc["observe_delivery"] and doc["registration"] == "registered"
                     and doc["delivery"] in {"unknown", "pending"}))


def project(session, tenant, order_id):
    from ..api.sale_terms import SaleTermsRepository

    accepted = SaleTermsRepository(session, tenant).find(order_id=order_id)
    payment = storage.operation(session, tenant, "payment", order_id)
    docs = storage.table(session, DOCUMENTS)
    values = session.execute(select(
        docs.c.id, docs.c.payment_id, docs.c.refund_id, docs.c.purpose, docs.c.currency, docs.c.minor_units,
        docs.c.scale, docs.c.registration, docs.c.delivery, docs.c.dispatch,
    ).where(docs.c.tenant_id == tenant, docs.c.order_id == order_id).order_by(docs.c.created_at, docs.c.id)).mappings()
    money = payment["request"].get("money") if payment else None
    return {
        "order_id": order_id,
        "confirmation": {"status": "confirmed" if accepted is not None else "unavailable",
                         "sale_terms_version": accepted.version if accepted is not None else None,
                         "accepted_at": accepted.accepted_at if accepted is not None else None},
        "payment": {"operation_id": payment["id"], "status": (payment["result"] or {}).get("status", "unknown"),
                    "money": {**money, "scale": payment["request"]["currency_scale"]}} if money is not None else None,
        "documents": [{"document_id": value["id"], "payment_operation_id": value["payment_id"],
                       "refund_operation_id": value["refund_id"], "purpose": value["purpose"],
                       "money": projection_money(value) if value["dispatch"] != "blocked" else None,
                       "registration_status": value["registration"],
                       "delivery_status": value["delivery"],
                       **({"reconciliation_required": True} if value["dispatch"] == "blocked" or (
                           value["dispatch"] == "in_flight" and value["registration"] == "unknown"
                       ) else {})}
                      for value in values],
    }


def reserve_settlement(session, tenant, order_id):
    """Called under the order lock as part of the existing delivery transition."""
    from . import checkout_adapter_refunds as refunds

    if not wire.enabled():
        return
    payment = storage.operation(session, tenant, "payment", order_id, locked=True)
    if payment is None or payment["request"].get("fiscal_mode") != "prepayment_and_settlement":
        return
    if not enabled():
        raise wire.AdapterError("checkout_fiscal_unavailable")
    parent = payment_document(session, tenant, payment["id"])
    if parent is None:
        raise wire.AdapterError("checkout_fiscal_snapshot_unavailable")
    history = refunds.records(session, tenant, payment)
    pending = any((row["result"] or {}).get("status") not in {"succeeded", "failed"} for row in history)
    final = [row for row in history if (row["result"] or {}).get("status") == "succeeded"]
    available = parent["minor_units"] - sum(row["minor_amount"] for row in final)
    if available == 0:
        return
    allocations = [{"line_id": name, "quantity": format(qty.normalize(), "f"), "minor_amount": amount}
                   for name, (qty, amount) in refunds.remainder(payment["refund_basis"], final).items()]
    dispatch = "queued"
    try:
        if pending or parent["registration"] == "failed" or (payment["result"] or {}).get("status") != "succeeded":
            raise wire.AdapterError("checkout_fiscal_settlement_unconfirmed")
        _lines(_accepted(session, tenant, order_id), allocations, parent["scale"], available)
    except wire.AdapterError:
        dispatch = "blocked"
        allocations = []
    _add_document(session, payment, "settlement", wire.client_money(parent["currency"], available, parent["scale"]),
                  dispatch=dispatch, allocations=allocations)


def reconcile_settlement(tenant, identity, *, bind):
    if not enabled():
        return
    with session_scope(tenant_id=tenant, bind=bind) as session:
        table = storage.table(session, DOCUMENTS)
        doc = session.execute(select(table).where(
            table.c.tenant_id == tenant, table.c.id == identity, table.c.purpose == "settlement",
        ).with_for_update()).mappings().one_or_none()
        if not needs_observation(doc):
            return
        payment = storage.operation(session, tenant, "payment", doc["order_id"])
        if payment is None or payment["id"] != doc["payment_id"] or not (payment["result"] or {}).get("external_id"):
            return
        profile = storage.profiles(session, tenant, payment["profile_id"], payment["profile_version"])
        if profile is None:
            return
        adapter, manifest = wire.installed("payment", profile["adapter_id"], profile["adapter_version"])
        if wire.FISCAL_SETTLEMENT not in manifest.capabilities:
            return
        context = storage.context(profile)
        request = {"operation_id": str(identity), "order_id": doc["order_id"], "payment_operation_id": str(payment["id"]),
                   "payment_external_id": payment["result"]["external_id"],
                   "payment_money": payment["request"]["money"],
                   "money": wire.money_view(doc["currency"], doc["minor_units"]), **lookup_identity(doc)}
        start = doc["dispatch"] == "queued"
        if start:
            parent = payment_document(session, tenant, payment["id"])
            if parent is None or parent["registration"] != "registered":
                if parent is not None and (parent["registration"] == "failed" or parent["dispatch"] == "closed"):
                    session.execute(update(table).where(table.c.tenant_id == tenant, table.c.id == identity)
                                    .values(dispatch="blocked"))
                return
            request["fiscal"] = fiscal_input(session, doc, doc["allocations"], parent)
            session.execute(update(table).where(table.c.tenant_id == tenant, table.c.id == identity).values(dispatch="in_flight"))
    try:
        method = adapter.issue_fiscal_document if start else adapter.lookup_fiscal_document
        result = wire.FiscalObservation.model_validate(call_adapter(method, context, request))
    except Exception:
        return
    with session_scope(tenant_id=tenant, bind=bind) as session:
        storage.operation(session, tenant, "payment", doc["order_id"], locked=True)
        observe(session, doc, result)
