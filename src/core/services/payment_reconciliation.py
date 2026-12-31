"""Bounded background reads of pinned checkout operations."""

import logging
import os
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from threading import Lock
from time import monotonic

from sqlalchemy import create_engine, text

from ..db import build_database_url, session_scope
from ..mw.tenant import integration_access_mode
from ..payments.checkout_config import historic_payment, reconciliation_tenants, reconciliation_connector
from ..payments.service import PaymentService
from ..repositories.agent_stock import AgentStockRepository
from ..repositories.tenants import maintenance_tenants
from . import checkout_adapter_flow as installed_flow, checkout_adapter_refunds as installed_refunds
from . import checkout_adapters as installed_wire
from . import checkout_payment_notifications as notifications
from . import checkout_fiscal as fiscal
from . import checkout_shipment_actions as shipment_actions
from .checkout_legacy_ports import LegacyPortUnavailable, configured_pins
from .checkout_provider_profiles import provider_encryption_key


logger = logging.getLogger(__name__)
INTERVAL_SECONDS = 30
PASS_SECONDS = 12.0
OPERATION_SECONDS = 5.0
MAX_OPERATIONS = 16
MAX_TENANTS = 16
PER_TENANT = 4

# Background reads and their guard do not consume the request/TTL connection pool.
_engine = create_engine(
    build_database_url(), pool_size=2, max_overflow=0, pool_timeout=1, pool_pre_ping=True,
    connect_args={"connect_timeout": 2, "options": "-c timezone=UTC -c lock_timeout=500ms -c statement_timeout=2s"},
)
_pass_lock = Lock()
_last_tenant = ""


@dataclass
class Sweep:
    cutoff: datetime
    after: tuple[datetime, str, str] | None = None


_sweeps: dict[str, Sweep] = {}


def _legacy_pins():
    try:
        return tuple(pin for pin in configured_pins("payment") if pin.env("reconcile") == "1")
    except LegacyPortUnavailable:
        return ()


def _legacy_enabled():
    return bool(_legacy_pins())


def _installed_enabled():
    return installed_wire.enabled() and os.getenv("CHECKOUT_ADAPTERS_V1_RECONCILIATION") == "1"


def enabled() -> bool:
    return integration_access_mode() == "saas" and (_legacy_enabled() or _installed_enabled())


def _candidates(tenant: str, sweep: Sweep, limit: int):
    providers = [pin.persisted_id for pin in _legacy_pins()]
    if not providers:
        return []
    after_at, after_id, after_kind = sweep.after or (None, None, None)
    with session_scope(tenant_id=tenant, bind=_engine) as session:
        return session.execute(text("""
            WITH known_payments AS (
                SELECT p.id, p.order_id, p.currency, p.amount, p.status, p.created_at, o.channel
                FROM payments AS p
                JOIN orders AS o ON (o.tenant_id, o.id) = (p.tenant_id, p.order_id)
                WHERE p.tenant_id = :tenant AND p.provider = ANY(:providers)
                  AND nullif(p.provider_intent_id, '') IS NOT NULL
                  AND o.channel IN ('web', 'agent')
            ), operations AS (
                SELECT 'payment' AS kind, id, id AS payment_id, order_id, channel, created_at
                FROM known_payments WHERE status IN ('created', 'pending', 'requires_action')
                UNION ALL
                SELECT 'refund', r.id, p.id, p.order_id, p.channel, r.created_at
                FROM known_payments AS p JOIN payment_refunds AS r ON r.payment_id = p.id AND r.currency = p.currency
                WHERE r.retry_deadline IS NOT NULL AND nullif(r.provider_refund_id, '') IS NOT NULL
                  AND ((p.status = 'succeeded' AND r.status = 'pending')
                    OR (p.status IN ('succeeded', 'refunded') AND r.status = 'succeeded'
                        AND r.payload->>'itemized_receipt' = 'true'
                        AND COALESCE(r.payload->>'receipt_registration', 'pending') = 'pending')
                    OR (p.status = 'refunded' AND r.status = 'succeeded' AND r.amount = p.amount
                        AND r.payload->>'receipt_registration' = 'pending'))
                UNION ALL
                SELECT 'receipt', p.id, p.id, p.order_id, p.channel, p.created_at
                FROM known_payments AS p JOIN yookassa_payment_receipts AS r
                    ON (r.tenant_id, r.order_id, r.payment_id) = (:tenant, p.order_id, p.id)
                WHERE p.status IN ('succeeded', 'refunded') AND r.registration_status = 'pending'
            )
            SELECT * FROM operations
            WHERE created_at <= :cutoff AND (
                CAST(:after_at AS timestamptz) IS NULL OR (created_at, id, kind) > (:after_at, :after_id, :after_kind)
            )
            ORDER BY created_at, id, kind LIMIT :limit
        """), {
            "tenant": tenant, "providers": providers, "cutoff": sweep.cutoff,
            "after_at": after_at, "after_id": after_id, "after_kind": after_kind, "limit": limit,
        }).all()


def _locked_reservation(session, service: PaymentService, tenant: str, work):
    order = service._get_order(work.order_id, lock=True, skip_locked=True)
    if order is None or order["tenant_id"] != tenant or order["channel"] != work.channel:
        return None
    if work.channel == "web":
        return AgentStockRepository(session, tenant).get(work.order_id)

    # The expiry and buyer paths lock the agent quote before the payment.
    return session.execute(text("""
        SELECT * FROM agent_checkout_quotes
        WHERE tenant_id = :tenant AND order_id = :order AND payment_id = :payment
        FOR UPDATE SKIP LOCKED
    """), {"tenant": tenant, "order": work.order_id, "payment": work.payment_id}).one_or_none()


def _reconcile(tenant: str, work, deadline: float) -> None:
    with session_scope(tenant_id=tenant, bind=_engine) as session:
        if not session.scalar(text("""
            SELECT enabled FROM tenants WHERE id = :tenant AND enabled FOR SHARE SKIP LOCKED
        """), {"tenant": tenant}):
            return
        service = PaymentService(session)
        reservation = _locked_reservation(session, service, tenant, work)
        if reservation is None or reservation.payment_id != work.payment_id or reservation.tenant_id != tenant:
            return
        row = service.repo.get_by_id(work.payment_id, lock=True, skip_locked=True)
        if (
            row is None or row["tenant_id"] != tenant or row["order_id"] != reservation.order_id
            or not historic_payment(row["provider"]) or not row["provider_intent_id"]
            or reservation.terms["currency"] != row["currency"]
            or row["amount"] != Decimal(reservation.terms["total"])
        ):
            return
        if row["provider"] not in {pin.persisted_id for pin in _legacy_pins()}:
            return
        if work.kind == "payment" and service.repo.latest_id_for_order(work.order_id) != work.payment_id:
            return

        connector = reconciliation_connector(
            reservation, deadline=min(deadline, monotonic() + OPERATION_SECONDS), session=session,
        )
        if work.kind == "payment":
            service.refresh_checkout_payment(reservation, skip_locked=True, read_only_connector=connector)
        elif work.kind == "refund":
            service.refresh_known_test_refund(row, work.id, connector)
        else:
            service.refresh_pending_test_receipt(row, connector)


def _scan(deadline: float) -> int:
    global _last_tenant
    configured = reconciliation_tenants()
    managed_enabled = provider_encryption_key() is not None and any(pin.env("enabled") == "1" for pin in _legacy_pins())
    tenants = ([tenant for tenant in maintenance_tenants() if managed_enabled or tenant in configured]
               if managed_enabled or configured else [])
    if not tenants:
        _sweeps.clear()
        return 0
    for tenant in _sweeps.keys() - set(tenants):
        del _sweeps[tenant]
    start = bisect_right(tenants, _last_tenant)
    checked = 0
    for offset in range(min(MAX_TENANTS, len(tenants))):
        if checked >= MAX_OPERATIONS or monotonic() >= deadline:
            break
        tenant = tenants[(start + offset) % len(tenants)]
        _last_tenant = tenant
        sweep = _sweeps.setdefault(tenant, Sweep(datetime.now(timezone.utc)))
        limit = min(PER_TENANT, MAX_OPERATIONS - checked)
        try:
            candidates = _candidates(tenant, sweep, limit)
        except Exception:
            logger.warning("Could not select test payment reconciliation candidates")
            continue
        processed = 0
        for work in candidates:
            if monotonic() >= deadline:
                break
            sweep.after = work.created_at, work.id, work.kind
            processed += 1
            checked += 1
            try:
                _reconcile(tenant, work, deadline)
            except ValueError:
                # The existing paths record verified mismatches. Other provider/profile errors retry.
                continue
            except Exception:
                logger.warning("Test payment reconciliation operation rolled back")
        if processed == len(candidates) < limit:
            del _sweeps[tenant]
    return checked


_installed_position = ("", {})
_INSTALLED_CANDIDATES = """
    SELECT * FROM (
        SELECT started_at AS at, kind, id, order_id, target
        FROM checkout_adapter_operations AS o
        WHERE tenant_id=:tenant AND COALESCE(result->>'dispatch_state','') <> 'queued' AND (
            (kind='payment' AND (COALESCE(result->>'status','unknown') IN ('unknown','pending')
                OR ((request->>'observe_receipt')::boolean IS TRUE AND request->>'fiscal_mode' IS NULL
                    AND NOT EXISTS (SELECT FROM checkout_adapter_receipt_events e
                        WHERE e.tenant_id=o.tenant_id AND e.kind='payment' AND e.operation_id=o.id
                        AND e.status IN ('succeeded','cancelled'))) {payment_fiscal}))
            OR (kind='shipping' AND COALESCE(result->>'dispatch_state','') <> 'in_flight'
                AND COALESCE(result->>'status','unknown') NOT IN ('delivered','failed','cancelled'))
        )
        UNION ALL
        SELECT r.created_at, 'refund', r.id, o.order_id, ''
        FROM checkout_adapter_refunds r
        JOIN checkout_adapter_operations o ON (o.id,o.tenant_id)=(r.payment_id,r.tenant_id)
        WHERE r.tenant_id=:tenant AND COALESCE(r.result->>'dispatch_state','') <> 'queued' AND (
            COALESCE(r.result->>'status','pending')='pending'
            OR ((o.request->>'observe_receipt')::boolean IS TRUE AND o.request->>'fiscal_mode' IS NULL AND NOT EXISTS (
                SELECT FROM checkout_adapter_receipt_events e WHERE e.tenant_id=r.tenant_id
                AND e.kind='refund' AND e.operation_id=r.id AND e.status IN ('succeeded','cancelled'))) {refund_fiscal}
        )
        {settlement_fiscal}
        {shipment_action}
    ) operations
    WHERE CAST(:after_at AS timestamptz) IS NULL OR (at,id,kind) > (:after_at,:after_id,:after_kind)
    ORDER BY at,id,kind LIMIT :limit
"""

_FISCAL_OBSERVABLE = """
    d.dispatch NOT IN ('closed','blocked') AND (
        d.registration IN ('unknown','pending')
        OR (d.observe_delivery AND d.registration='registered' AND d.delivery IN ('unknown','pending'))
    )
"""


def _installed_candidates():
    due_actions = ("""UNION ALL SELECT a.created_at, 'shipment-action', a.id, '', ''
        FROM checkout_shipment_actions a WHERE a.tenant_id=:tenant
        AND a.claimed_at IS NOT NULL AND a.status IN ('unknown','pending')""" if shipment_actions.enabled() else "")
    if not fiscal.enabled():
        return _INSTALLED_CANDIDATES.format(
            payment_fiscal="", refund_fiscal="", settlement_fiscal="", shipment_action=due_actions,
        )
    return _INSTALLED_CANDIDATES.format(
        payment_fiscal=f"""OR EXISTS (SELECT FROM checkout_fiscal_documents d
            WHERE d.tenant_id=o.tenant_id AND d.payment_id=o.id AND d.purpose IN ('sale','prepayment')
            AND {_FISCAL_OBSERVABLE})""",
        refund_fiscal=f"""OR EXISTS (SELECT FROM checkout_fiscal_documents d
            WHERE d.tenant_id=r.tenant_id AND d.refund_id=r.id AND {_FISCAL_OBSERVABLE})""",
        settlement_fiscal=f"""UNION ALL SELECT d.created_at, 'settlement', d.id, d.order_id, ''
            FROM checkout_fiscal_documents d WHERE d.tenant_id=:tenant AND d.purpose='settlement'
            AND {_FISCAL_OBSERVABLE}""",
        shipment_action=due_actions,
    )


def _wake_payment(tenant):
    from . import checkout_adapter_storage as storage

    wake = None
    try:
        with session_scope(tenant_id=tenant, bind=_engine) as session:
            wake = notifications.take_wake(session, tenant)
            row = storage.operation(session, tenant, "payment", wake.order_id) if wake is not None else None
        if row is not None and row["id"] == wake.operation_id:
            installed_flow.dispatch(row)
    except Exception:
        logger.warning("Installed checkout notification lookup deferred")
    return wake.operation_id if wake is not None else None


def _scan_installed(deadline, budget):
    global _installed_position
    from . import checkout_adapter_storage as storage

    tenants = maintenance_tenants()
    if not tenants:
        return 0
    last_tenant, cursors = _installed_position
    cursors = {tenant: value for tenant, value in cursors.items() if tenant in tenants}
    start = bisect_right(tenants, last_tenant)
    checked = 0
    for offset in range(min(MAX_TENANTS, len(tenants))):
        if checked >= budget or monotonic() >= deadline:
            break
        tenant = tenants[(start + offset) % len(tenants)]
        last_tenant = tenant
        after_at, after_id, after_kind = cursors.get(tenant, (None, None, None))
        limit = min(PER_TENANT, budget - checked)
        woken = _wake_payment(tenant) if notifications.enabled() and limit > 1 else None
        if woken is not None:
            checked += 1
            limit -= 1
        with session_scope(tenant_id=tenant, bind=_engine) as session:
            installed_refunds.release_stale_queued(session, tenant)
            work = session.execute(text(_installed_candidates()), dict(
                tenant=tenant, after_at=after_at, after_id=after_id, after_kind=after_kind, limit=limit,
            )).all()
        processed = 0
        for item in work:
            if monotonic() >= deadline:
                break
            cursors[tenant] = item.at, item.id, item.kind
            processed += 1
            checked += 1
            if item.kind == "payment" and item.id == woken:
                continue
            try:
                if item.kind == "shipment-action":
                    shipment_actions.reconcile(tenant, item.id, bind=_engine)
                    continue
                if item.kind == "settlement":
                    fiscal.reconcile_settlement(tenant, item.id, bind=_engine)
                    continue
                with session_scope(tenant_id=tenant, bind=_engine) as session:
                    kind = "payment" if item.kind == "refund" else item.kind
                    row = storage.operation(session, tenant, kind, item.order_id, target=item.target)
                    refund = (next((r for r in installed_refunds.records(session, tenant, row) if r["id"] == item.id), None)
                              if row is not None and item.kind == "refund" else None)
                if refund is not None:
                    installed_refunds.dispatch(row, refund, False)
                elif row is not None and item.kind != "refund":
                    installed_flow.dispatch(row)
            except Exception:
                logger.warning("Installed checkout reconciliation operation deferred")
        if processed == len(work) < limit:
            cursors.pop(tenant, None)
    _installed_position = last_tenant, cursors
    return checked


def reconcile_once() -> int:
    """Run one locally bounded pass and return the number of candidates examined."""
    if not enabled() or not _pass_lock.acquire(blocking=False):
        return 0
    try:
        deadline = monotonic() + PASS_SECONDS
        with session_scope(tenant_id="", bind=_engine) as guard:
            acquired = guard.scalar(text("""
                SELECT pg_try_advisory_xact_lock(hashtextextended('onesell:test-payment-reconciliation', 0))
            """))
            if not acquired:
                return 0
            if _installed_enabled():
                checked = _scan_installed(deadline, MAX_OPERATIONS // 2 if _legacy_enabled() else MAX_OPERATIONS)
            else:
                checked = 0
            return checked + (_scan(deadline) if _legacy_enabled() and monotonic() < deadline else 0)
    finally:
        _pass_lock.release()
