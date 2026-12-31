"""Quote binding and one-time external writes with version-pinned lookup."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import urlencode
from uuid import UUID, uuid4

from httpx import TimeoutException
from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import OperationalError

from ..db import session_scope
from ..repositories.payments import PaymentsRepository, apply_payment_order_status, payment_order
from ..repositories.agent_stock import AgentStockRepository
from . import checkout_adapter_refunds as refunds
from . import checkout_payment_notifications as notifications
from . import checkout_shipment_actions as shipment_actions
from .checkout_private_transport import call_adapter as call_private_adapter
from . import checkout_adapter_storage as storage, checkout_adapters as wire, checkout_logistics as logistics
from . import checkout_merchant_address as merchant_address
from . import checkout_fiscal as fiscal

QUOTE_PREFIX = "v1a_"
TERMINAL_PAYMENTS = {"succeeded", "failed", "cancelled"}
TERMINAL_SHIPMENTS = {"delivered", "failed", "cancelled"}


def payment_hold_live(hold, identity):
    return hold is not None and hold.state == "held" and not hold.due and hold.payment_id == str(identity)


def public_operation(row, receipt=None, *, show_redirect=True):
    result = row["result"] or {}
    result_view = {"tracking_number": result["tracking_number"]} if result.get("tracking_number") else {}
    if row["kind"] == "payment":
        result_view["receipt_status"] = receipt
        if row["request"].get("money") is not None:
            amount = row["request"]["money"]
            result_view["money"] = wire.client_money(amount["currency"], amount["minor_units"],
                                                    row["request"]["currency_scale"])
    elif "parcel_ids" in row["request"]:
        result_view["parcel_ids"] = row["request"]["parcel_ids"]
    if show_redirect and (redirect := result.get("redirect_url")):
        result_view["next_action"] = {"type": "redirect", "redirect_url": redirect}
    return {"operation_id": row["id"], "profile_id": row["profile_id"], "profile_version": row["profile_version"],
            "method_id": row["method_id"], "order_id": row["order_id"], "status": result.get("status", "unknown"),
            "dispatch_state": "queued" if result.get("dispatch_state") == "queued" else (
                "reconciliation_required" if result.get("status") in (None, "unknown") else "recorded"),
            **({"shipment_id": row["target"]} if row["kind"] == "shipping" and row["target"] else {}),
            **result_view}


def priced_cart(lines, subtotal, currency, places, shipping_minor):
    return {"currency": currency, "scale": places,
            "unit_minor_units": {line["offer_id"]: wire.minor_amount(line["price"], places) for line in lines},
            "subtotal_minor_units": wire.minor_amount(subtotal, places),
            "total_minor_units": wire.minor_amount(subtotal, places) + shipping_minor}


def shipment_items(session, tenant, planned, pricing):
    offers = storage.table(session, "offers")
    products = storage.table(session, "products")
    prices = pricing["unit_minor_units"]
    names = dict(session.execute(select(offers.c.id, products.c.title).select_from(
        offers.join(products, offers.c.product_id == products.c.id)
    ).where(offers.c.id.in_(prices.keys()), products.c.tenant_id == tenant)).all())
    if names.keys() != prices.keys() or any(not title or not title.strip() for title in names.values()):
        raise wire.AdapterError("checkout_shipping_items_unavailable")
    places = pricing["scale"]
    return {
        offer: {"title": names[offer].strip()[:255],
                "unit_price": format(Decimal(units).scaleb(-places), f".{places}f"),
                "weight_g": planned["metrics"][offer]["weight_g"]}
        for offer, units in prices.items()
    }


def consume_quote(session, tenant, terms, quantities, token, pickup, *, order_id, currency, recipient, items, subtotal,
                  buyer_id=None):
    invalid = wire.AdapterError("shipping_quote_invalid")
    if not wire.enabled() or terms is None or terms.settings is None:
        raise invalid
    try:
        key = UUID(token.removeprefix(QUOTE_PREFIX))
    except ValueError:
        raise invalid from None
    table = storage.table(session, storage.QUOTE)
    quote = session.execute(select(table).where(table.c.id == key, table.c.tenant_id == tenant,
                                               table.c.expires_at > func.clock_timestamp()).with_for_update()).mappings().one_or_none()
    if quote is None or quote["cart"] != quantities or quote["terms_version"] != terms.version or quote["order_id"] is not None:
        raise invalid
    storage.lock(session, tenant, quote["profile_id"])
    profile, _, manifest = storage.current(session, tenant, quote["profile_id"], "shipping", quote["method_id"])
    snapshot = quote["snapshot"]
    if profile["version"] != quote["profile_version"] or snapshot["currency"] != currency:
        raise invalid
    prices = snapshot.get("pricing")
    if prices is None:
        raise wire.AdapterError("checkout_shipping_quote_price_changed")
    try:
        shipping_minor = wire.minor_amount(snapshot["amount"], prices["scale"])
        current = priced_cart(items, subtotal, currency, wire.scale(currency), shipping_minor)
    except (ValueError, KeyError, ArithmeticError):
        raise wire.AdapterError("checkout_shipping_quote_price_changed") from None
    if current != prices:
        raise wire.AdapterError("checkout_shipping_quote_price_changed")
    if wire.MERCHANT_QUOTE in manifest.capabilities:
        if pickup is not None or any(value is not None for value in recipient):
            raise invalid
        saved = merchant_address.verify_quote_address(session, tenant, buyer_id, snapshot.get("merchant_address"))
        if quote["expires_at"] <= session.scalar(select(func.clock_timestamp())):
            raise invalid
        session.execute(update(table).where(table.c.id == key, table.c.tenant_id == tenant).values(order_id=order_id))
        return {
            "method": "delivery", "fee": snapshot["amount"], "currency": currency,
            "address": {"display": saved.display}, "min_days": snapshot["min_days"], "max_days": snapshot["max_days"],
        }, Decimal(snapshot["amount"]), saved.address_id
    if "logistics" in snapshot and logistics.plan(session, tenant, quantities, locked=True) != snapshot["logistics"]:
        raise invalid
    points = {point["id"]: point.get("address", point["label"]) for point in snapshot["points"]}
    mode = snapshot.get("delivery_mode", "pickup_point" if points else "door")
    if (mode == "pickup_point") != (pickup is not None) or (pickup is not None and pickup not in points):
        raise invalid
    name, phone, address = recipient
    if (not name or not phone or (mode == "door" and address != snapshot.get("destination"))
            or (mode == "pickup_point" and address is not None)
            or any(value and not value.isprintable() for value in recipient)):
        raise wire.AdapterError("shipping_recipient_invalid")
    # The private snapshot contains recipient data and the external quote reference.
    # The public order snapshot contains display fields only.
    snapshot = {**snapshot, "pickup_point_id": pickup, "recipient": {"name": name, "phone": phone, "address": address}}
    if snapshot.get("dispatch") is not None:
        snapshot["items"] = shipment_items(session, tenant, snapshot["logistics"], prices)
    if quote["expires_at"] <= session.scalar(select(func.clock_timestamp())):
        raise invalid
    session.execute(update(table).where(table.c.id == key, table.c.tenant_id == tenant).values(order_id=order_id, snapshot=snapshot))
    return {"method": "carrier", "provider": profile["adapter_id"], "fee": snapshot["amount"],
            "currency": currency, "managed_checkout": True, "address": {"display": points[pickup] if pickup else address},
            **({"pickup_point_code": pickup} if pickup else {}),
            **{key: snapshot[key] for key in ("min_days", "max_days") if key in snapshot}}, Decimal(snapshot["amount"]), None


def prepare_payment(session, tenant, order, hold, profile_id, profile_version, method_id, preferred_host,
                    *, quote_id=None):
    from .checkout_common import seller_return_url

    order_id = order["id"]
    existing = storage.operation(session, tenant, "payment", order_id)
    if existing is not None:
        _same_choice(existing, profile_id, profile_version, method_id)
        return existing, (existing["result"] or {}).get("dispatch_state") == "queued"
    payments = PaymentsRepository(session)
    if (order["status"] != "new" or hold.state != "held" or hold.due or hold.payment_id is not None
            or payments.latest_id_for_order(order_id) is not None or not order["total"] or order["total"] <= 0):
        raise wire.AdapterError("checkout_adapter_order_conflict")
    storage.lock(session, tenant, profile_id)
    profile, adapter, manifest = storage.current(session, tenant, profile_id, "payment", method_id)
    if profile["version"] != profile_version:
        raise wire.AdapterError("checkout_adapter_profile_changed")
    if hold.currency != profile["currency"]:
        raise wire.AdapterError("checkout_adapter_currency_mismatch")
    profile_context = storage.context(profile)
    identity = uuid4()
    places = wire.scale(hold.currency)
    basis = (refunds.basis(session, tenant, order_id, order["total"], places)
             if {"payment.refund", "payment.minor-units"}.intersection(manifest.capabilities) else None)
    linked = {"quote_id": quote_id} if quote_id else {"order_id": order_id}
    return_url = seller_return_url(session, tenant, preferred_host=preferred_host) + "?" + urlencode(linked)
    request = {"operation_id": str(identity), "order_id": order_id, "method_id": method_id,
               "amount": wire.money(order["total"], places), "currency": hold.currency, "observe_receipt": "payment.receipt" in manifest.capabilities,
               "return_url": return_url}
    if "payment.minor-units" in manifest.capabilities:
        if basis is None:
            raise wire.AdapterError("checkout_adapter_order_conflict")
        request.update(money=wire.money_view(hold.currency, wire.minor_amount(order["total"], places)),
                       allocations=refunds.adapter_allocations(basis["lines"]), currency_scale=places)
    policy = fiscal.policy(adapter, manifest, profile["settings"])
    if policy is not None and policy["mode"] != "off":
        if not fiscal.enabled():
            raise wire.AdapterError("checkout_fiscal_unavailable")
        request["fiscal_mode"] = policy["mode"]
        request["observe_fiscal_delivery"] = wire.FISCAL_DELIVERY_OBSERVATION in manifest.capabilities
    stock = AgentStockRepository(session, tenant)
    config = SimpleNamespace(provider=profile["adapter_id"], shop_id=None, secret_ref=None, return_url=request["return_url"])
    stock.reserve_payment(order_id, str(identity), order["total"], config)
    payments.create_intent(str(identity), order_id, order["total"], hold.currency, profile["adapter_id"], "pending",
                               {wire.PAYMENT_MARKER: True}, {})
    row = _insert(session, tenant, profile, identity, request, "payment", refund_basis=basis)
    notifications.bind(session, row, adapter, manifest, profile_context)
    if "fiscal_mode" in request:
        fiscal.reserve_payment(session, row, order, policy)
    return row, True


def _accepted_quote(session, tenant, order_id):
    table = storage.table(session, storage.QUOTE)
    return session.execute(
        select(table).where(table.c.tenant_id == tenant, table.c.order_id == order_id)
    ).mappings().one_or_none()


def _merchant_money(order, snapshot):
    delivery = order["shipping"]
    if "merchant_address" not in snapshot:
        return None
    try:
        pricing = snapshot["pricing"]
        currency, places = pricing["currency"], pricing["scale"]
        if (currency != delivery["currency"] or currency != snapshot["currency"]
                or currency != (order.get("currency") or currency) or places != snapshot["currency_scale"]):
            return None
        fee = wire.minor_amount(snapshot["amount"], places)
        final_total = pricing["total_minor_units"]
        if (fee != wire.minor_amount(delivery["fee"], places) or final_total != wire.minor_amount(order["total"], places)
                or final_total != pricing["subtotal_minor_units"] + fee):
            return None
        return wire.client_money(currency, final_total, places), wire.client_money(currency, fee, places)
    except (ValueError, TypeError, ArithmeticError, KeyError):
        return None


def merchant_delivery_money(session, tenant, orders):
    candidates = {}
    for order in orders:
        shipping = order["shipping"]
        if (isinstance(shipping, dict) and shipping.get("method") == "delivery"
                and {"currency", "min_days", "max_days"} <= shipping.keys()):
            candidates[order["id"]] = order
    if not candidates:
        return {}
    table = storage.table(session, storage.QUOTE)
    accepted = session.execute(select(table.c.order_id, table.c.snapshot).where(
        table.c.tenant_id == tenant, table.c.order_id.in_(list(candidates)),
    ))
    result = {}
    for order_id, snapshot in accepted:
        amounts = _merchant_money(candidates[order_id], snapshot)
        if amounts is not None:
            result[order_id] = amounts
    return result


def _quote_for_order(session, tenant, order_id):
    quote = _accepted_quote(session, tenant, order_id)
    if quote is None or "merchant_address" in quote["snapshot"]:
        raise wire.AdapterError("checkout_adapter_operation_not_found")
    return quote


def shipment_target(session, tenant, order_id, target):
    quote = _quote_for_order(session, tenant, order_id)
    parcels = quote["snapshot"].get("logistics", {}).get("parcels", [])
    if not parcels:
        if target is not None:
            raise wire.AdapterError("checkout_adapter_operation_not_found")
        return quote, None
    if target is None and len(parcels) != 1:
        raise wire.AdapterError("checkout_adapter_shipment_target_conflict")
    allowed = next((p for p in parcels if target is None or p["id"] == target), None)
    if allowed is None:
        raise wire.AdapterError("checkout_adapter_operation_not_found")
    return quote, allowed


def prepare_shipment(session, tenant, order_id, target=None, parcel_ids=None):
    order = payment_order(session, order_id, lock=True)
    if order is None or order["tenant_id"] != tenant:
        raise wire.AdapterError("checkout_adapter_operation_not_found")
    if target is not None and parcel_ids is None:
        current = storage.operation(session, tenant, "shipping", order_id, target=target)
        if current is not None:
            return current, (current["result"] or {}).get("dispatch_state") == "queued"
    if parcel_ids is None:
        quote, parcel = shipment_target(session, tenant, order_id, target)
        target = parcel["id"] if parcel else ""
        parcel_ids = [target] if parcel else []
    else:
        quote = _quote_for_order(session, tenant, order_id)
        known = {part["id"] for part in quote["snapshot"].get("logistics", {}).get("parcels", [])}
        if not target or not parcel_ids or len(set(parcel_ids)) != len(parcel_ids) or not set(parcel_ids) <= known:
            raise wire.AdapterError("checkout_adapter_shipment_target_conflict")
        parcel = None
    parcel_ids = sorted(parcel_ids)
    existing = storage.operation(session, tenant, "shipping", order_id, target=target)
    if existing is not None:
        prior = existing["request"].get("parcel_ids", [target] if target else [])
        if prior != parcel_ids:
            raise wire.AdapterError("checkout_adapter_shipment_target_conflict")
        return existing, (existing["result"] or {}).get("dispatch_state") == "queued"
    if order["channel"] not in {"web", "agent"} or order["status"] != "paid":
        raise wire.AdapterError("checkout_adapter_order_conflict")
    profile = storage.profiles(session, tenant, quote["profile_id"], quote["profile_version"])
    if profile is None or profile["kind"] != "shipping":
        raise wire.AdapterError("checkout_adapter_profile_unavailable")
    _, manifest = wire.installed("shipping", profile["adapter_id"], profile["adapter_version"])
    storage.context(profile)
    identity = uuid4()
    snapshot = quote["snapshot"]
    request = {"operation_id": str(identity), "order_id": order_id, "method_id": quote["method_id"],
               "quote_ref": snapshot["quote_ref"], "pickup_point_id": snapshot["pickup_point_id"],
               "recipient": snapshot["recipient"], "cart": parcel["contents"] if parcel else quote["cart"]}
    if snapshot.get("dispatch") is not None:
        if len(parcel_ids) != len(snapshot["dispatch"]["parcels"]) and "shipping.split" not in manifest.capabilities:
            raise wire.AdapterError("checkout_adapter_method_unavailable")
        operations = storage.table(session, storage.OPERATION)
        prior = session.execute(select(operations.c.request).where(operations.c.tenant_id == tenant,
                                operations.c.kind == "shipping", operations.c.order_id == order_id)).scalars()
        if any(set(parcel_ids).intersection(req.get("parcel_ids", ())) for req in prior):
            raise wire.AdapterError("checkout_adapter_shipment_target_conflict")
        request.update(dispatch=snapshot["dispatch"], parcel_ids=parcel_ids, sender_ref=str(identity))
        if snapshot.get("items") is not None:
            request["items"] = snapshot["items"]
        request.pop("cart")
    elif parcel:
        request.update(parcel=parcel, shipment_id=target, origin=snapshot["logistics"]["origin"],
                       destination=snapshot["destination"])
    elif parcel_ids:
        raise wire.AdapterError("checkout_adapter_method_unavailable")
    return _insert(session, tenant, profile, identity, request, "shipping", target), True


def shipment_operation(session, tenant, order_id, target, *, locked=False):
    if target is not None:
        return storage.operation(session, tenant, "shipping", order_id, target=target, locked=locked)
    _, parcel = shipment_target(session, tenant, order_id, None)
    return storage.operation(session, tenant, "shipping", order_id, target=parcel["id"] if parcel else "", locked=locked)


def shipment_projection(session, tenant, order_id, *, status=None, seller_view=False, can_write=False):
    if not wire.enabled():
        return None
    try:
        quote = _quote_for_order(session, tenant, order_id)
    except wire.AdapterError:
        return None
    snapshot = quote["snapshot"]
    method = snapshot.get("delivery_mode")
    parcels = snapshot.get("logistics", {}).get("parcels", [])
    lookup = {parcel["id"]: parcel for parcel in parcels}
    assigned = set()
    profile = storage.profiles(session, tenant, quote["profile_id"], quote["profile_version"])
    capabilities = set()
    if seller_view and profile is not None:
        try:
            _, manifest = wire.installed("shipping", profile["adapter_id"], profile["adapter_version"])
            capabilities = set(manifest.capabilities)
        except wire.AdapterError:
            pass
    table = storage.table(session, storage.OPERATION)
    operations = session.execute(select(table).where(table.c.tenant_id == tenant, table.c.kind == "shipping",
                                 table.c.order_id == order_id).order_by(table.c.target)).mappings()
    shipments = []
    async_cancel = "shipping.cancel-async" in capabilities
    async_label = "shipping.label-async" in capabilities
    async_enabled = shipment_actions.enabled()
    action_statuses = defaultdict(dict)
    if async_enabled and (async_cancel or async_label):
        actions = storage.table(session, shipment_actions.TABLE)
        kinds = [action for action, admitted in (("cancel", async_cancel), ("label", async_label)) if admitted]
        for operation, action, result in session.execute(select(
            actions.c.shipment_operation_id, actions.c.action, actions.c.status,
        ).where(
            actions.c.tenant_id == tenant, actions.c.action.in_(kinds),
            actions.c.shipment_operation_id.in_(select(table.c.id).where(
                table.c.tenant_id == tenant, table.c.kind == "shipping", table.c.order_id == order_id,
            )),
        )):
            action_statuses[operation][action] = result
    for row in operations:
        ids = row["request"].get("parcel_ids", [row["target"]] if row["target"] in lookup else [])
        assigned.update(ids)
        items = {}
        for identity in ids:
            for offer, qty in lookup[identity]["contents"].items():
                items[offer] = items.get(offer, 0) + qty
        projected = {**public_operation(row), "parcel_ids":ids,
                     "items":[{"offer_id":offer,"quantity":qty} for offer,qty in sorted(items.items())]}
        if seller_view:
            state = projected["status"]
            actions = []
            saved_actions = action_statuses.get(row["id"], {})
            has_reference = bool((row["result"] or {}).get("external_id"))
            if capabilities and can_write and state not in TERMINAL_SHIPMENTS:
                actions.append("reconcile")
                can_cancel = (async_enabled and "cancel" not in saved_actions
                              if async_cancel else "shipping.cancel" in capabilities)
                if can_cancel and state in {"pending", "created"} and has_reference:
                    actions.append("cancel")
            if state in {"created", "in_transit", "delivered"}:
                if async_label:
                    if saved_actions.get("label") == "succeeded":
                        actions.append("label")
                    elif async_enabled and can_write and has_reference and "label" not in saved_actions:
                        actions.append("prepare_label")
                elif "shipping.label" in capabilities:
                    actions.append("label")
            projected["actions"] = actions
            if saved_actions:
                projected["action_statuses"] = saved_actions
        shipments.append(projected)
    if seller_view:
        unassigned = sorted(lookup.keys() - assigned)
        groups = ([[part] for part in unassigned] if "shipping.split" in capabilities or snapshot.get("dispatch") is None
                  else [unassigned] if unassigned else [])
        for group in groups:
            target = group[0]
            if any(row.get("shipment_id") == target for row in shipments):
                target = "remaining-" + target
            shipments.append({"shipment_id": target, "parcel_ids": group, "status": None,
                              "actions": ["create"] if can_write and status == "paid" and capabilities else []})
    expires_at = quote["expires_at"]
    places = snapshot.get("currency_scale")
    if places is None:
        places = -Decimal(snapshot["amount"]).as_tuple().exponent
    pickup_id = snapshot.get("pickup_point_id")
    point = next((point for point in snapshot["points"] if point["id"] == pickup_id), None)
    delivery = {"delivery_mode": method, "money": wire.client_money(snapshot["currency"], wire.minor_amount(snapshot["amount"], places), places),
                "eta": {"min_days": snapshot["min_days"], "max_days": snapshot["max_days"]},
                "address": point["address"] if point is not None else snapshot.get("destination"),
                "label": point["label"] if point is not None else None, "pickup_point_id": pickup_id,
                "expires_at": expires_at}
    if seller_view:
        mass = {row["parcel_id"]:row for row in snapshot.get("masses", [])}
        delivery["parcels"] = [
            {"parcel_id": parcel["id"],
             "outer_mm": {key.removesuffix("_mm"): value for key, value in parcel["dimensions_mm"].items()},
             "gross_g": parcel["gross_weight_g"],
             "volumetric_weight_g": snapshot["volumetric_g"].get(parcel["id"]),
             "chargeable_weight_g": mass.get(parcel["id"], {}).get("chargeable_g"),
             "items": [{"offer_id":offer,"quantity":qty} for offer,qty in sorted(parcel["contents"].items())]}
            for parcel in parcels
        ]
    return {**delivery, "shipments": shipments}


def shipment_label(row):
    tenant = row["tenant_id"]
    result = row["result"] or {}
    if result.get("status") in {None, "unknown", "failed", "cancelled"}:
        raise wire.AdapterError("checkout_adapter_order_conflict")
    with session_scope(tenant_id=tenant) as session:
        adapter, manifest, profile = shipment_actions.adapter_for(session, row)
        external_id = result.get("external_id")
        request = {**row["request"], "external_id": external_id}
        async_label = "shipping.label-async" in manifest.capabilities
        if async_label:
            if not shipment_actions.enabled():
                raise wire.AdapterError("checkout_adapter_method_unavailable")
            action = shipment_actions.action_for(session, row, "label")
            if action is None or action["status"] != "succeeded" or action["shipment_ref"] != external_id:
                raise wire.AdapterError("checkout_shipment_action_not_ready_conflict")
            request.update(shipment_actions.request_for(row, action))
        elif "shipping.label" not in manifest.capabilities:
            raise wire.AdapterError("checkout_adapter_method_unavailable")
        elif external_id is None:
            raise wire.AdapterError("checkout_adapter_label_unavailable")
        context = storage.context(profile)
    try:
        label = call_private_adapter(adapter.label, context, request) if async_label else adapter.label(context, request)
        if (set(label) != {"status", "content_type", "content"} or label["status"] != "ready"
                or label["content_type"] != "application/pdf" or type(label["content"]) is not bytes
                or len(label["content"]) > 2_000_000 or not label["content"].startswith(b"%PDF-")):
            raise ValueError("Invalid shipment label")
    except Exception:
        raise wire.AdapterError("checkout_adapter_label_unavailable") from None
    return label["content"]


def _same_choice(row, profile, version, method):
    if (row["profile_id"], row["profile_version"], row["method_id"]) != (profile, version, method):
        raise wire.AdapterError("checkout_adapter_operation_conflict")


def _insert(session, tenant, profile, identity, request, kind, target="", *, refund_basis=None):
    table = storage.table(session, storage.OPERATION)
    return session.execute(insert(table).values(id=identity, tenant_id=tenant, kind=kind,
                           order_id=request["order_id"], profile_id=profile["profile_id"],
                           profile_version=profile["version"], method_id=request["method_id"], request=request,
                           started_at=func.clock_timestamp(), target=target, refund_basis=refund_basis,
                           result={"dispatch_state": "queued"}).returning(table)).mappings().one()


def expire_queued_payment(session, tenant, order_id, payment_id):
    """Expire only operations that have never crossed the dispatch fence."""
    current = storage.operation(session, tenant, "payment", order_id, locked=True)
    if (current is None or str(current["id"]) != payment_id
            or (current["result"] or {}).get("dispatch_state") != "queued"):
        return False
    table = storage.table(session, storage.OPERATION)
    session.execute(update(table).where(table.c.id == current["id"], table.c.tenant_id == tenant)
                    .values(result={"status": "cancelled"}))
    if fiscal.enabled() and current["request"].get("fiscal_mode"):
        document = fiscal.payment_document(session, tenant, current["id"])
        if document is not None:
            fiscal.observe(session, document, None, close=True)
    return True


def _claim_dispatch(row):
    tenant, kind, order_id = row["tenant_id"], row["kind"], row["order_id"]
    with session_scope(tenant_id=tenant) as session:
        order = payment_order(session, order_id, lock=True)
        if order is None or order["tenant_id"] != tenant:
            raise wire.AdapterError("checkout_adapter_operation_not_found")
        current = storage.operation(session, tenant, kind, order_id, target=row["target"], locked=True)
        if current is None or current["id"] != row["id"]:
            raise wire.AdapterError("checkout_adapter_operation_not_found")
        if (current["result"] or {}).get("dispatch_state") != "queued":
            return False
        if kind == "payment":
            storage.lock(session, tenant, current["profile_id"])
            active = storage.profiles(session, tenant, current["profile_id"])
            if active is None or active["disabled"] or not wire.allowed(tenant, kind, active["adapter_id"]):
                raise wire.AdapterError("checkout_adapter_profile_unavailable")
            stock = AgentStockRepository(session, tenant)
            hold = stock.get(order_id)
            if (order["status"] != "new" or hold is None or hold.due or hold.state != "held"
                    or hold.payment_id != str(row["id"])):
                raise wire.AdapterError("checkout_adapter_order_conflict")
            if current["request"].get("fiscal_mode"):
                if not fiscal.enabled():
                    raise wire.AdapterError("checkout_fiscal_unavailable")
                fiscal.check_before_dispatch(session, order, current)
                document = fiscal.payment_document(session, tenant, current["id"])
                if document is None:
                    raise wire.AdapterError("checkout_fiscal_snapshot_unavailable")
                fiscal.mark_linked_in_flight(session, document)
            stock.mark_dispatch(order_id)
            if not stock.get(order_id).dispatch_started:
                raise wire.AdapterError("checkout_adapter_order_conflict")
        elif order["status"] != "paid":
            raise wire.AdapterError("checkout_adapter_order_conflict")
        table = storage.table(session, storage.OPERATION)
        session.execute(update(table).where(table.c.id == row["id"], table.c.tenant_id == tenant)
                        .values(result={"dispatch_state": "in_flight"}))
        return True


def _record_shipment(row, result, *, first_response):
    tenant = row["tenant_id"]
    try:
        with session_scope(tenant_id=tenant) as session:
            current = storage.operation(session, tenant, "shipping", row["order_id"], target=row["target"], locked=True)
            if current is None or any(current[key] != row[key] for key in
                                      ("id", "profile_id", "profile_version", "method_id", "request")):
                return public_operation(row)
            existing = current["result"] or {}
            phase = existing.get("dispatch_state")
            if phase == "queued" or (phase == "in_flight") != first_response:
                return public_operation(current)
            status = existing.get("status")
            if status in TERMINAL_SHIPMENTS:
                return public_operation(current)
            anchor = existing.get("lookup_anchor") or existing.get("external_id")
            observed = result.get("external_id")
            if anchor and observed != anchor:
                return public_operation(current)
            if result["status"] == "unknown":
                if not first_response:
                    return public_operation(current)
                # The private first-response reference is only for lookup.
                result = {"status": "unknown", **({"lookup_anchor": observed} if observed else {})}
            ranks = {"pending": 0, "created": 1, "in_transit": 2, "delivered": 3}
            if ranks.get(result["status"], 3) < ranks.get(status, -1):
                return public_operation(current)
            table = storage.table(session, storage.OPERATION)
            session.execute(update(table).where(table.c.id == row["id"], table.c.tenant_id == tenant).values(result=result))
        return public_operation({**current, "result": result})
    except OperationalError:
        # Without a committed first response, the durable claim still blocks lookup.
        return public_operation(row)


def dispatch(row, start=False, *, cancel=False):
    tenant, kind = row["tenant_id"], row["kind"]
    terminal = TERMINAL_PAYMENTS if kind == "payment" else TERMINAL_SHIPMENTS
    previous = row["result"] or {}
    phase = previous.get("dispatch_state")
    if (phase == "queued" and not start) or (kind == "shipping" and phase == "in_flight"):
        return public_operation(row)
    show_redirect = True
    with session_scope(tenant_id=tenant) as session:
        receipt = refunds.receipt_status(session,tenant,kind,row["id"]) if kind == "payment" else None
        if kind == "payment" and previous.get("redirect_url"):
            show_redirect = payment_hold_live(AgentStockRepository(session, tenant).get(row["order_id"]), row["id"])
        fiscal_mode = row["request"].get("fiscal_mode")
        if fiscal_mode and not fiscal.enabled():
            return public_operation(row, receipt, show_redirect=False)
        document = fiscal.payment_document(session, tenant, row["id"]) if fiscal_mode else None
        if previous.get("status") in terminal and (kind == "shipping" or (
            not fiscal.needs_observation(document) if fiscal_mode else receipt in {"succeeded", "cancelled"}
        )):
            return public_operation(row, receipt)
        profile = storage.profiles(session, tenant, row["profile_id"], row["profile_version"])
        if profile is None:
            raise wire.AdapterError("checkout_adapter_profile_unavailable")
        adapter, manifest = wire.installed(kind, profile["adapter_id"], profile["adapter_version"])
        context = storage.context(profile)
    if previous.get("status") in terminal and not fiscal.needs_observation(document) and "payment.receipt" not in manifest.capabilities:
        return public_operation(row, receipt, show_redirect=show_redirect)

    if cancel:
        if f"{kind}.cancel" not in manifest.capabilities:
            raise wire.AdapterError("checkout_adapter_method_unavailable")
        if not previous.get("external_id"):
            raise wire.AdapterError("checkout_adapter_order_conflict")
        if previous.get("status") in terminal:
            return public_operation(row, receipt)
    if start:
        start = _claim_dispatch(row)
        row = {**row, "result": {"dispatch_state": "in_flight"}}
        if kind == "shipping" and not start:
            return public_operation(row)
    method = {"payment": "cancel_payment", "shipping": "cancel_shipment"}[kind] if cancel else (
        {"payment": "start_payment", "shipping": "create_shipment"} if start else
              {"payment": "lookup_payment", "shipping": "lookup_shipment"})[kind]
    request = {key: value for key, value in row["request"].items()
               if key not in {"observe_receipt", "fiscal_mode", "observe_fiscal_delivery"}}
    if not start:
        request["external_id"] = previous.get("external_id")
        if kind == "shipping" and not cancel and "lookup_anchor" in previous:
            request["external_id"] = previous["lookup_anchor"]
    validator = wire.PaymentResult if kind == "payment" else wire.ShipmentResult
    try:
        if fiscal_mode and document is None:
            return public_operation(row, receipt)
        if document is not None:
            if start:
                with session_scope(tenant_id=tenant) as session:
                    request["fiscal"] = fiscal.fiscal_input(session, document, row["refund_basis"]["lines"])
            else:
                request.update(fiscal.lookup_identity(document))
        if kind == "payment" and "money" in request:
            request = {key: value for key, value in request.items() if key not in {"amount", "currency", "currency_scale"}}
        operation = getattr(adapter, method)
        if kind == "shipping" or document is not None or wire.PAYMENT_NOTIFICATION in manifest.capabilities:
            raw = call_private_adapter(operation, context, request)
        else:
            raw = operation(context, request)
        reported = None
        if document is not None:
            raw, reported = fiscal.split_observation(raw)
        validated = (wire.payment_wire_result(raw, validator, request, row["request"].get("currency_scale"))
                     if kind == "payment" else validator.model_validate(raw))
        result = validated.model_dump(exclude_none=True, exclude_defaults=True)
    except (TimeoutError, TimeoutException):
        if kind != "shipping" or not start:
            return public_operation(row, receipt, show_redirect=show_redirect)
        result = {"status": "unknown", "parcel_ids": request.get("parcel_ids", [])}
    except Exception:
        return public_operation(row, receipt, show_redirect=show_redirect)
    redirect = result.get("redirect_url")
    if redirect and wire.payment_redirect_host(redirect) not in manifest.redirect_hosts:
        return public_operation(row, receipt, show_redirect=show_redirect)
    if kind == "shipping":
        if "parcel_ids" in request and sorted(result.get("parcel_ids", [])) != request["parcel_ids"]:
            return public_operation(row)
        return _record_shipment(row, result, first_response=start)
    if kind == "payment" and (result["amount"] != row["request"]["amount"] or result["currency"] != row["request"]["currency"]):
        return public_operation(row, receipt, show_redirect=show_redirect)

    with session_scope(tenant_id=tenant) as session:
        order = payment_order(session, row["order_id"], lock=True) if kind == "payment" else None
        current = storage.operation(session, tenant, kind, row["order_id"], target=row["target"], locked=True)
        existing = current["result"] or {}
        if kind == "payment" and result["status"] in {"pending", "unknown"}:
            hold = AgentStockRepository(session, tenant).get(row["order_id"])
            show_redirect = (order is not None and order["status"] == "new" and payment_hold_live(hold, current["id"]))
        if result["status"] == "unknown":
            if document is not None and existing.get("dispatch_state") != "queued":
                fiscal.observe(session, document, reported)
            return public_operation(current, receipt, show_redirect=show_redirect)
        if (existing.get("dispatch_state") == "queued"
                or existing.get("external_id") and existing["external_id"] != result.get("external_id")):
            return public_operation(current, receipt, show_redirect=False)
        status = result.pop("receipt_status", None)
        if existing.get("status") in terminal and result["status"] != existing["status"]:
            return public_operation(current, receipt)
        if kind == "payment" and "payment.receipt" in manifest.capabilities:
            refunds.record_receipt(session,tenant,"payment",row["id"],status)
            receipt = refunds.receipt_status(session,tenant,"payment",row["id"])
        if document is not None:
            fiscal.observe(session, document, reported, close=result["status"] in {"failed", "cancelled"})
        if existing.get("status") in terminal:
            return public_operation(current, receipt)
        if kind == "payment" and result["status"] == "pending":
            if not show_redirect:
                result.pop("redirect_url", None)
            elif (not redirect and existing.get("status") == "pending" and existing.get("external_id") == result["external_id"]
                  and (saved := existing.get("redirect_url")) and wire.payment_redirect_host(saved) in manifest.redirect_hosts):
                result["redirect_url"] = saved
        table = storage.table(session, storage.OPERATION)
        session.execute(update(table).where(table.c.id == row["id"], table.c.tenant_id == tenant).values(result=result))
        if kind == "payment":
            payments = PaymentsRepository(session)
            payment = payments.get_by_id(str(row["id"]), lock=True)
            if payment is None or payment["tenant_id"] != tenant or payment["order_id"] != row["order_id"]:
                raise wire.AdapterError("checkout_adapter_operation_conflict")
            action = {"type": "redirect", "redirect_url": result["redirect_url"]} if result.get("redirect_url") else {}
            payments.update_intent(payment["id"], status=result["status"], next_action=action,
                                       provider_intent_id=result.get("external_id"))
            if payment["status"] != result["status"]:
                payments.add_event(payment["id"], "intent.reconciled", {"status": result["status"]}, None)
                apply_payment_order_status(session, row["order_id"], result["status"])
        return public_operation({**current, "result": result}, receipt, show_redirect=show_redirect)
