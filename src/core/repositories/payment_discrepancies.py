"""Keep a journal of mismatched responses for already known test operations."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from ..db import build_database_url, session_scope

Operation = Literal["payment", "refund"]
DiscrepancyState = Literal["open", "resolved"]

# The payment transaction keeps its row lock until the observation is recorded.
# A separate pool leaves connections available even when all payment workers are holding locks.
_journal_engine = create_engine(
    build_database_url(), connect_args={"options": "-c timezone=UTC"},
    pool_pre_ping=True, pool_size=2, max_overflow=0,
)


class PaymentDiscrepancy(BaseModel):
    order_id: str
    operation: Operation
    reason: Literal["invalid_response"]
    first_seen_at: datetime
    last_seen_at: datetime
    resolved_at: datetime | None


class PaymentDiscrepancies(BaseModel):
    records: list[PaymentDiscrepancy]
    has_more: bool


def record_invalid_response(tenant_id: str, order_id: str, operation: Operation, operation_id: str) -> None:
    # Persist the observation even when the caller rejects the response and rolls back.
    with session_scope(tenant_id=tenant_id, bind=_journal_engine) as session:
        session.execute(text("""
            INSERT INTO payment_discrepancies
                (tenant_id, order_id, operation, operation_id, reason, first_seen_at, last_seen_at)
            VALUES (:tenant, :order, :operation, :operation_id, 'invalid_response',
                    statement_timestamp(), statement_timestamp())
            ON CONFLICT (tenant_id, order_id, operation, operation_id) WHERE resolved_at IS NULL
            DO UPDATE SET last_seen_at = excluded.last_seen_at
        """), {"tenant": tenant_id, "order": order_id, "operation": operation, "operation_id": operation_id})


def resolve(session: Session, tenant_id: str, order_id: str, operation: Operation, operation_id: str) -> None:
    session.execute(text("""
        UPDATE payment_discrepancies SET resolved_at = clock_timestamp()
        WHERE tenant_id = :tenant AND order_id = :order AND operation = :operation
          AND operation_id = :operation_id AND resolved_at IS NULL
    """), {"tenant": tenant_id, "order": order_id, "operation": operation, "operation_id": operation_id})


def resolve_verified_source_payment(tenant_id: str, order_id: str, payment_id: str) -> None:
    # This read is already verified. The subsequent refund read has its own outcome.
    with session_scope(tenant_id=tenant_id, bind=_journal_engine) as session:
        resolve(session, tenant_id, order_id, "payment", payment_id)


def list_discrepancies(
    session: Session, tenant_id: str, *, state: DiscrepancyState, order_id: str | None, limit: int,
) -> PaymentDiscrepancies:
    rows = session.execute(text("""
        SELECT order_id, operation, reason, first_seen_at, last_seen_at, resolved_at
        FROM payment_discrepancies
        WHERE tenant_id = :tenant AND (resolved_at IS NULL) = :open
          AND (:order IS NULL OR order_id = :order)
        ORDER BY last_seen_at DESC, id DESC
        LIMIT :limit
    """), {"tenant": tenant_id, "open": state == "open", "order": order_id, "limit": limit + 1}).mappings().all()
    return PaymentDiscrepancies(records=[PaymentDiscrepancy(**row) for row in rows[:limit]], has_more=len(rows) > limit)
