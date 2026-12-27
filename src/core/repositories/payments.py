from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from typing import Any, Dict, Optional

from sqlalchemy import MetaData, Table, select, insert, text, update
from sqlalchemy.orm import Session

from ..payments.schemas import RefundSummary


from ..table_metadata import reflected_tables
from .agent_stock import AgentStockRepository


PaymentRow = Dict[str, Any]


def payment_order(session, order_id, *, lock=False, skip_locked=False):
    orders, = reflected_tables(session, "orders")
    query = select(orders).where(orders.c.id == order_id)
    if lock:
        query = query.with_for_update(key_share=True, skip_locked=skip_locked)
    result = session.execute(query).mappings().one_or_none()
    return dict(result) if result is not None else None


def managed_carrier_order(session, tenant, order_id):
    return session.scalar(text("""
        SELECT (shipping->'managed_checkout') = 'true'::jsonb FROM order_deliveries
        WHERE tenant_id=:tenant AND order_id=:order
    """), {"tenant": tenant, "order": order_id}) is True


def apply_payment_order_status(session, order_id, payment_status, *, stock_state=None):
    status = {"succeeded": "paid", "failed": "payment_failed", "cancelled": "payment_failed",
              "refunded": "refunded"}.get(payment_status)
    if status is None:
        return
    orders, = reflected_tables(session, "orders")
    order = session.execute(update(orders).where(orders.c.id == order_id)
                            .values(status=status, updated_at=datetime.now(timezone.utc))
                            .returning(orders.c.tenant_id)).one_or_none()
    if order:
        state = stock_state or ("consumed" if payment_status == "succeeded" else "released")
        AgentStockRepository(session, order.tenant_id).settle(order_id, state)


def get_refund_summary(
    session: Session, *, tenant_id: str, order_id: str, payment_id: str | None,
) -> RefundSummary | None:
    if payment_id is None:
        return None

    row = session.execute(text("""
        SELECT p.currency,
               COALESCE(SUM(r.amount) FILTER (WHERE r.status = 'succeeded'), 0) AS refunded_amount,
               COALESCE(SUM(r.amount) FILTER (WHERE r.status IN ('created', 'pending')), 0) AS pending_amount
        FROM payments p
        JOIN payment_refunds r ON r.payment_id = p.id AND r.currency = p.currency
        WHERE p.tenant_id = :tenant AND p.order_id = :order_id AND p.id = :payment_id
        GROUP BY p.currency
    """), {"tenant": tenant_id, "order_id": order_id, "payment_id": payment_id}).one_or_none()
    if row is None or (row.refunded_amount == 0 and row.pending_amount == 0):
        return None
    return RefundSummary(
        currency=row.currency,
        refunded_amount=f"{row.refunded_amount:.2f}",
        pending_amount=f"{row.pending_amount:.2f}",
    )


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    raise TypeError(f"Unsupported type {type(value)!r} for JSON serialization")


def _sanitize_json(data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not data:
        return {}
    return json.loads(json.dumps(data, default=_json_default))


class PaymentsRepository:
    """Repository for payment intents and related entities."""

    def __init__(self, session: Session) -> None:
        self.session = session
        md = MetaData()
        connection = session.connection()
        self._payments = Table("payments", md, autoload_with=connection)
        self._payment_events = Table("payment_events", md, autoload_with=connection)
        self._payment_refunds = Table("payment_refunds", md, autoload_with=connection)

    # Payment intents -----------------------------------------------------------------
    def create_intent(
        self,
        payment_id: str,
        order_id: str,
        amount: Decimal | float,
        currency: str,
        provider: str,
        status: str,
        metadata: Dict[str, Any],
        provider_payload: Dict[str, Any],
        client_secret: Optional[str] = None,
        provider_intent_id: Optional[str] = None,
        next_action: Optional[Dict[str, Any]] = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        self.session.execute(
            insert(self._payments).values(
                {
                    "id": payment_id,
                    "order_id": order_id,
                    "amount": amount,
                    "currency": currency,
                    "provider": provider,
                    "provider_intent_id": provider_intent_id,
                    "status": status,
                    "client_secret": client_secret,
                    "metadata": _sanitize_json(metadata),
                    "provider_payload": _sanitize_json(provider_payload),
                    "next_action": _sanitize_json(next_action),
                    "created_at": now,
                    "updated_at": now,
                }
            )
        )

    def update_intent(
        self,
        payment_id: str,
        *,
        status: Optional[str] = None,
        provider_intent_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        provider_payload: Optional[Dict[str, Any]] = None,
        next_action: Optional[Dict[str, Any]] = None,
    ) -> None:
        values: Dict[str, Any] = {"updated_at": datetime.now(timezone.utc)}
        if status is not None:
            values["status"] = status
        if provider_intent_id is not None:
            values["provider_intent_id"] = provider_intent_id
        if client_secret is not None:
            values["client_secret"] = client_secret
        if metadata is not None:
            values["metadata"] = _sanitize_json(metadata)
        if provider_payload is not None:
            values["provider_payload"] = _sanitize_json(provider_payload)
        if next_action is not None:
            values["next_action"] = _sanitize_json(next_action)

        self.session.execute(
            update(self._payments)
            .where(self._payments.c.id == payment_id)
            .values(values)
        )

    def get_by_id(self, payment_id: str, *, lock: bool = False, skip_locked: bool = False) -> Optional[PaymentRow]:
        query = select(self._payments).where(self._payments.c.id == payment_id)
        if lock:
            query = query.with_for_update(skip_locked=skip_locked)
        row = self.session.execute(query).mappings().first()
        return dict(row) if row else None

    def latest_id_for_order(self, order_id: str) -> str | None:
        payments = self._payments.c
        return self.session.scalar(
            select(payments.id)
            .where(payments.order_id == order_id)
            .order_by(payments.created_at.desc(), payments.id.desc())
            .limit(1)
        )

    def get_by_provider_intent(
        self, provider: str, provider_intent_id: str
    ) -> Optional[PaymentRow]:
        row = (
            self.session.execute(
                select(self._payments).where(
                    self._payments.c.provider == provider,
                    self._payments.c.provider_intent_id == provider_intent_id,
                )
            )
            .mappings()
            .first()
        )
        return dict(row) if row else None

    # Events -------------------------------------------------------------------------
    def add_event(
        self,
        payment_id: str,
        event_type: str,
        payload: Dict[str, Any],
        provider_event_id: Optional[str] = None,
    ) -> int:
        res = self.session.execute(
            insert(self._payment_events).values(
                payment_id=payment_id,
                event_type=event_type,
                provider_event_id=provider_event_id,
                payload=_sanitize_json(payload),
            )
        )
        return int(res.inserted_primary_key[0])

    # Refunds ------------------------------------------------------------------------
    def create_refund(
        self,
        refund_id: str,
        payment_id: str,
        amount: Decimal | float,
        currency: str,
        status: str,
        payload: Dict[str, Any],
        provider_refund_id: Optional[str] = None,
        *,
        request_key_hash: str | None = None,
        retry_deadline: datetime | None = None,
    ) -> None:
        reservation = {}
        if request_key_hash is not None:
            reservation = {"request_key_hash": request_key_hash, "retry_deadline": retry_deadline}
        now = datetime.now(timezone.utc)
        self.session.execute(
            insert(self._payment_refunds).values(
                {
                    **reservation,
                    "id": refund_id,
                    "payment_id": payment_id,
                    "amount": amount,
                    "currency": currency,
                    "status": status,
                    "provider_refund_id": provider_refund_id,
                    "payload": _sanitize_json(payload),
                    "created_at": now,
                    "updated_at": now,
                }
            )
        )

    def update_refund(
        self,
        refund_id: str,
        *,
        status: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        provider_refund_id: Optional[str] = None,
    ) -> None:
        values: Dict[str, Any] = {"updated_at": datetime.now(timezone.utc)}
        if status is not None:
            values["status"] = status
        if payload is not None:
            values["payload"] = _sanitize_json(payload)
        if provider_refund_id is not None:
            values["provider_refund_id"] = provider_refund_id

        self.session.execute(
            update(self._payment_refunds)
            .where(self._payment_refunds.c.id == refund_id)
            .values(values)
        )

    def get_refund(self, refund_id: str) -> Optional[PaymentRow]:
        row = (
            self.session.execute(
                select(self._payment_refunds).where(
                    self._payment_refunds.c.id == refund_id
                )
            )
            .mappings()
            .first()
        )
        return dict(row) if row else None

    def list_refunds_for_payment(self, payment_id: str) -> list[PaymentRow]:
        rows = (
            self.session.execute(
                select(self._payment_refunds).where(
                    self._payment_refunds.c.payment_id == payment_id
                )
            )
            .mappings()
            .all()
        )
        return [dict(r) for r in rows]

