"""Guard absolute UNF snapshots and reconcile verified inventory movements."""

from dataclasses import dataclass
from decimal import Decimal
import json
import os
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..mw.tenant import integration_access_mode


class StockReconciliationError(ValueError):
    pass


@dataclass(frozen=True)
class StockScope:
    tenant_id: str
    source_id: UUID
    offer_id: str
    warehouse_id: str


@dataclass(frozen=True)
class StockMovement:
    id: UUID
    order_id: str
    qty: Decimal


@dataclass(frozen=True)
class StockReconciliation:
    revision: int
    qty: Decimal
    active: bool
    pending: tuple[StockMovement, ...]


def _scope_key(tenant_id: str, offer_id: str, warehouse_id: str) -> str:
    return json.dumps(["unf-stock", tenant_id, offer_id, warehouse_id], ensure_ascii=False)


def _lock_stock_scope(session: Session, tenant_id: str, offer_id: str, warehouse_id: str) -> None:
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {
        "key": _scope_key(tenant_id, offer_id, warehouse_id),
    })


def lock_snapshot_batch(session: Session, tenant_id: str, rows) -> frozenset[tuple[str, str]]:
    if integration_access_mode() != "saas":
        return frozenset()
    scopes = sorted({
        (row["offer_id"], row["warehouse_id"]) for row in rows
        if isinstance(row.get("offer_id"), str) and isinstance(row.get("warehouse_id"), str)
    })
    if not scopes:
        return frozenset()
    session.execute(text("""
        SELECT pg_advisory_xact_lock(hashtextextended(locks.key, 0))
        FROM jsonb_array_elements_text(CAST(:keys AS jsonb)) WITH ORDINALITY AS locks(key, position)
        ORDER BY locks.position
    """), {"keys": json.dumps([_scope_key(tenant_id, offer_id, warehouse_id) for offer_id, warehouse_id in scopes])}).all()
    # Settlement locks the same stock rows in this order even when the
    # incoming batch listed them in reverse. Response indexes stay intact.
    guarded = session.execute(text("""
        SELECT s.offer_id, s.warehouse_id, g.stock_id IS NOT NULL AS guarded
        FROM stocks s JOIN offers o ON o.id=s.offer_id JOIN products p ON p.id=o.product_id
        JOIN jsonb_to_recordset(CAST(:scopes AS jsonb)) AS scope(offer_id text, warehouse_id text)
          ON scope.offer_id=s.offer_id AND scope.warehouse_id=s.warehouse_id
        LEFT JOIN unf_stock_guards g ON g.tenant_id=p.tenant_id AND g.stock_id=s.id
        WHERE p.tenant_id=:tenant
        ORDER BY s.offer_id, s.warehouse_id FOR NO KEY UPDATE OF s
    """), {"tenant": tenant_id, "scopes": json.dumps([
        {"offer_id": offer_id, "warehouse_id": warehouse_id} for offer_id, warehouse_id in scopes
    ])})
    # Registration also needs the advisory lock, so a plain row cannot become
    # guarded midway through this batch. Quantities are read again when used.
    return frozenset((row.offer_id, row.warehouse_id) for row in guarded if row.guarded)


def _locked_stock(session: Session, tenant_id: str, offer_id: str, warehouse_id: str, *, registered_only=False):
    _lock_stock_scope(session, tenant_id, offer_id, warehouse_id)
    return session.execute(text("""
        SELECT s.id, s.qty
        FROM stocks s JOIN offers o ON o.id=s.offer_id JOIN products p ON p.id=o.product_id
        WHERE p.tenant_id=:tenant_id AND s.offer_id=:offer_id AND s.warehouse_id=:warehouse_id
          AND (NOT :registered_only OR EXISTS (
              SELECT FROM unf_stock_guards WHERE tenant_id=:tenant_id AND stock_id=s.id
          ))
        FOR NO KEY UPDATE OF s
    """), {"tenant_id": tenant_id, "offer_id": offer_id, "warehouse_id": warehouse_id,
           "registered_only": registered_only}).one_or_none()


def _guard(session: Session, tenant_id: str, stock_id: int):
    return session.execute(text("""
        SELECT source_id, active, revision FROM unf_stock_guards WHERE tenant_id=:tenant AND stock_id=:stock
    """), {"tenant": tenant_id, "stock": stock_id}).one_or_none()


def _advance(session: Session, tenant_id: str, stock_id: int) -> int | None:
    return session.scalar(text("""
        UPDATE unf_stock_guards SET revision=revision+1
        WHERE tenant_id=:tenant AND stock_id=:stock RETURNING revision
    """), {"tenant": tenant_id, "stock": stock_id})


def protect_snapshot(session: Session, tenant_id: str, offer_id: str, warehouse_id: str, qty: float) -> None:
    if integration_access_mode() != "saas":
        return
    stock = _locked_stock(session, tenant_id, offer_id, warehouse_id, registered_only=True)
    if stock is None:
        return
    proposed = Decimal(str(qty))
    if proposed < 0:
        raise StockReconciliationError("unf_stock_invalid_quantity")
    if proposed > stock.qty:
        raise StockReconciliationError("unf_stock_reconciliation_required")
    if proposed != stock.qty:
        _advance(session, tenant_id, stock.id)


def record_consumption(session: Session, tenant_id: str, order_id: str, rows) -> None:
    if integration_access_mode() != "saas":
        return
    # The stock rows are already locked by settlement, so activation and
    # reconciliation cannot pass the same stock position while recording it.
    for row in rows:
        inserted = session.scalar(text("""
            INSERT INTO unf_stock_movements (id, tenant_id, stock_id, order_id, qty)
            SELECT :movement, tenant_id, stock_id, :order_id, :qty
            FROM unf_stock_guards WHERE tenant_id=:tenant AND stock_id=:stock AND active
            ON CONFLICT (stock_id, order_id) DO NOTHING RETURNING id
        """), {"movement": uuid4(), "tenant": tenant_id, "stock": row.id, "order_id": order_id, "qty": row.qty})
        if inserted is not None:
            _advance(session, tenant_id, row.id)


def _operator_stock(session: Session, scope: StockScope):
    if integration_access_mode() != "saas" or os.getenv("UNF_STOCK_GUARD_ENABLED") != "1":
        raise StockReconciliationError("unf_stock_guard_disabled")
    stock = _locked_stock(session, scope.tenant_id, scope.offer_id, scope.warehouse_id)
    if stock is None:
        raise StockReconciliationError("unf_stock_scope_not_found")
    guard = _guard(session, scope.tenant_id, stock.id)
    if guard is not None and guard.source_id != scope.source_id:
        raise StockReconciliationError("unf_stock_scope_not_found")
    return stock, guard


def _pending(session: Session, scope: StockScope, stock_id: int) -> tuple[StockMovement, ...]:
    rows = session.execute(text("""
        SELECT id, order_id, qty FROM unf_stock_movements
        WHERE tenant_id=:tenant AND stock_id=:stock AND reflected_at IS NULL
        ORDER BY order_id, id
    """), {"tenant": scope.tenant_id, "stock": stock_id})
    return tuple(StockMovement(row.id, row.order_id, row.qty) for row in rows)


def _validated_qty(qty: Decimal) -> Decimal:
    if not qty.is_finite() or not 0 <= qty < 1_000_000_000 or qty != qty.quantize(Decimal("0.001")):
        raise StockReconciliationError("unf_stock_invalid_quantity")
    return qty


def enable(
    session: Session, scope: StockScope, verified_qty: Decimal, *, expected_inactive_revision: int | None = None,
) -> StockReconciliation:
    stock, guard = _operator_stock(session, scope)
    if stock.qty != _validated_qty(verified_qty):
        raise StockReconciliationError("unf_stock_baseline_mismatch")
    if guard is None:
        if expected_inactive_revision is not None:
            raise StockReconciliationError("unf_stock_revision_conflict")
        session.execute(text("""
            INSERT INTO unf_stock_guards (tenant_id, stock_id, source_id, active, revision)
            VALUES (:tenant, :stock, :source, true, 1)
        """), {"tenant": scope.tenant_id, "stock": stock.id, "source": scope.source_id})
        return StockReconciliation(1, stock.qty, True, ())
    if guard.active and expected_inactive_revision is None:
        return StockReconciliation(guard.revision, stock.qty, True, _pending(session, scope, stock.id))
    if guard.active or type(expected_inactive_revision) is not int or expected_inactive_revision != guard.revision:
        raise StockReconciliationError("unf_stock_revision_conflict")
    revision = session.scalar(text("""
        UPDATE unf_stock_guards SET active=true, revision=revision+1
        WHERE tenant_id=:tenant AND stock_id=:stock RETURNING revision
    """), {"tenant": scope.tenant_id, "stock": stock.id})
    return StockReconciliation(revision, stock.qty, True, ())


def inspect(session: Session, scope: StockScope) -> StockReconciliation:
    stock, guard = _operator_stock(session, scope)
    if guard is None:
        raise StockReconciliationError("unf_stock_scope_not_found")
    return StockReconciliation(guard.revision, stock.qty, guard.active, _pending(session, scope, stock.id))


def _require_revision(guard, expected_revision: int) -> None:
    if guard is None or not guard.active:
        raise StockReconciliationError("unf_stock_scope_not_found")
    if guard.revision != expected_revision:
        raise StockReconciliationError("unf_stock_revision_conflict")


def reconcile(
    session: Session, scope: StockScope, expected_revision: int, verified_qty: Decimal, movement_ids: frozenset[UUID],
) -> StockReconciliation:
    """Apply a trusted source reconciliation. Callers must verify the source journal first."""
    stock, guard = _operator_stock(session, scope)
    _require_revision(guard, expected_revision)
    balance = _validated_qty(verified_qty)
    pending = _pending(session, scope, stock.id)
    if movement_ids != frozenset(movement.id for movement in pending):
        raise StockReconciliationError("unf_stock_movements_mismatch")
    if pending and balance > stock.qty:
        raise StockReconciliationError("unf_stock_restock_requires_confirmed_balance")
    if not pending and balance == stock.qty:
        return StockReconciliation(guard.revision, stock.qty, True, ())

    params = {"tenant": scope.tenant_id, "stock": stock.id, "qty": balance}
    if pending:
        session.execute(text("""
            UPDATE unf_stock_movements SET reflected_at=clock_timestamp()
            WHERE tenant_id=:tenant AND stock_id=:stock AND reflected_at IS NULL
        """), params)
    if balance != stock.qty:
        session.execute(text("""
            UPDATE stocks SET qty=:qty, updated_at=clock_timestamp() WHERE id=:stock
        """), params)
    revision = _advance(session, scope.tenant_id, stock.id)
    return StockReconciliation(revision, balance, True, ())


def disable(session: Session, scope: StockScope, expected_revision: int) -> StockReconciliation:
    stock, guard = _operator_stock(session, scope)
    _require_revision(guard, expected_revision)
    if _pending(session, scope, stock.id):
        raise StockReconciliationError("unf_stock_reconciliation_required")
    revision = session.scalar(text("""
        UPDATE unf_stock_guards SET active=false, revision=revision+1
        WHERE tenant_id=:tenant AND stock_id=:stock RETURNING revision
    """), {"tenant": scope.tenant_id, "stock": stock.id})
    # Keep the fence after offboarding. Previously queued legacy writes have
    # no version or source receipt and cannot safely become authoritative.
    return StockReconciliation(revision, stock.qty, False, ())
