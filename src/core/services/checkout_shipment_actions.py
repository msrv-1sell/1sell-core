"""Tenant-scoped cancel and label actions for installed async shipment adapters."""

import os
from uuid import uuid4

from sqlalchemy import func, insert, select, update

from ..db import session_scope
from . import checkout_adapter_storage as storage, checkout_adapters as wire
from .checkout_private_transport import call_adapter

TABLE = "checkout_shipment_actions"
_TERMINAL = {"succeeded", "failed"}
_ALLOWED = {"cancel": {"pending", "created"}, "label": {"created", "in_transit", "delivered"}}


def enabled():
    return wire.enabled() and os.getenv("CHECKOUT_ADAPTERS_V1_SHIPMENT_ACTIONS") == "1"


def adapter_for(session, shipment):
    profile = storage.profiles(session, shipment["tenant_id"], shipment["profile_id"], shipment["profile_version"])
    if profile is None or profile["kind"] != "shipping":
        raise wire.AdapterError("checkout_adapter_profile_unavailable")
    adapter, manifest = wire.installed("shipping", profile["adapter_id"], profile["adapter_version"])
    return adapter, manifest, profile


def action_for(session, shipment, action):
    table = storage.table(session, TABLE)
    return session.execute(select(table).where(
        table.c.tenant_id == shipment["tenant_id"], table.c.shipment_operation_id == shipment["id"],
        table.c.action == action,
    )).mappings().one_or_none()


def public(row):
    state = "queued" if row["claimed_at"] is None else (
        "reconciliation_required" if row["status"] == "unknown" else "recorded"
    )
    return {"operation_id": row["id"], "action": row["action"], "status": row["status"], "dispatch_state": state}


def reserve(session, shipment, action):
    """The caller holds the parent row under a seller write authorization."""
    table = storage.table(session, TABLE)
    row = action_for(session, shipment, action)
    if row is None:
        result = shipment["result"] or {}
        if result.get("status") not in _ALLOWED[action] or not result.get("external_id"):
            raise wire.AdapterError("checkout_adapter_order_conflict")
        row = session.execute(insert(table).values(
            tenant_id=shipment["tenant_id"], shipment_operation_id=shipment["id"],
            id=uuid4(), action=action, shipment_ref=result["external_id"],
        ).returning(table)).mappings().one()
    if row["claimed_at"] is not None:
        return row, False
    claimed = session.execute(update(table).where(
        table.c.tenant_id == shipment["tenant_id"], table.c.id == row["id"], table.c.claimed_at.is_(None),
    ).values(claimed_at=func.clock_timestamp()).returning(table)).mappings().one_or_none()
    return (claimed, True) if claimed is not None else (action_for(session, shipment, action), False)


def request_for(shipment, row):
    body = {"operation_id": str(row["id"]), "action": row["action"], "order_id": shipment["order_id"],
            "shipment_operation_id": str(shipment["id"]), "external_id": row["shipment_ref"]}
    if row["action_ref"] is not None:
        body["action_ref"] = row["action_ref"]
    return body


def dispatch(shipment, row, adapter, context, *, start, bind=None):
    if row["claimed_at"] is None or row["status"] in _TERMINAL:
        return row
    if (shipment["result"] or {}).get("external_id") != row["shipment_ref"]:
        return row
    method = adapter.start_shipment_action if start else adapter.lookup_shipment_action
    try:
        observation = wire.ShipmentActionResult.model_validate(call_adapter(method, context, request_for(shipment, row)))
    except Exception:
        return row
    if observation.operation_id != row["id"]:
        return row
    with session_scope(tenant_id=row["tenant_id"], bind=bind) as session:
        parent = storage.operation(session, row["tenant_id"], "shipping", shipment["order_id"],
                                   target=shipment["target"], locked=True)
        if parent is None or parent["id"] != row["shipment_operation_id"]:
            return row
        current = action_for(session, parent, row["action"])
        shipment_result = parent["result"] or {}
        if (current is None or current["status"] in _TERMINAL
                or shipment_result.get("external_id") != row["shipment_ref"]
                or (current["action_ref"] is not None and observation.action_ref not in (None, current["action_ref"]))):
            return current if current is not None else row
        status = current["status"] if observation.status == "unknown" else observation.status
        action_ref = current["action_ref"] or observation.action_ref
        if status == "succeeded" and row["action"] == "cancel":
            if shipment_result["status"] in {"delivered", "failed"}:
                return current
            operations = storage.table(session, storage.OPERATION)
            session.execute(update(operations).where(
                operations.c.tenant_id == parent["tenant_id"], operations.c.id == parent["id"],
            ).values(result={**shipment_result, "status": "cancelled"}))
        if (status, action_ref) == (current["status"], current["action_ref"]):
            return current
        table = storage.table(session, TABLE)
        return session.execute(update(table).where(
            table.c.tenant_id == current["tenant_id"], table.c.id == current["id"],
        ).values(status=status, action_ref=action_ref).returning(table)).mappings().one()


def reconcile(tenant, action_id, *, bind):
    with session_scope(tenant_id=tenant, bind=bind) as session:
        actions = storage.table(session, TABLE)
        row = session.execute(select(actions).where(actions.c.tenant_id == tenant, actions.c.id == action_id)
                              ).mappings().one_or_none()
        if row is None or row["claimed_at"] is None or row["status"] in _TERMINAL:
            return
        operations = storage.table(session, storage.OPERATION)
        shipment = session.execute(select(operations).where(
            operations.c.tenant_id == tenant, operations.c.id == row["shipment_operation_id"],
            operations.c.kind == "shipping",
        )).mappings().one_or_none()
        if shipment is None:
            return
        adapter, manifest, profile = adapter_for(session, shipment)
        if f"shipping.{row['action']}-async" not in manifest.capabilities:
            return
        context = storage.context(profile)
    dispatch(shipment, row, adapter, context, start=False, bind=bind)
