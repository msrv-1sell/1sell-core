"""Build and store private receipt data for sandbox payment dispatch."""

import json
from dataclasses import dataclass
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from ..services.checkout_legacy_ports import legacy_port
from . import refund_receipts


@dataclass(frozen=True)
class ReceiptConfig:
    vat_code: int
    payment_subject: str
    payment_mode: str
    delivery_vat_code: int | None = None

    @classmethod
    def from_profile(cls, value):
        return legacy_port("payment").adapter.receipt_config(value)



def reserve_receipt(session, config, *, tenant_id, order_id, payment_id, total, currency, record_disabled=False, provider=None):
    scope = {"tenant": tenant_id, "order": order_id, "payment": payment_id}
    if config is None:
        if record_disabled and refund_receipts.enabled(provider):
            session.execute(text("""
                INSERT INTO yookassa_payment_receipts (payment_id, order_id, tenant_id, receipt_disabled)
                VALUES (:payment, :order, :tenant, true)
            """), scope)
        return
    email = session.scalar(text("""
        SELECT CASE WHEN o.user_id IS NULL THEN o.guest_email
                    WHEN u.is_confirmed THEN u.email END
        FROM orders o
        LEFT JOIN users u ON u.id::text = o.user_id
        WHERE o.id = :order AND o.tenant_id = :tenant
    """), scope)
    rows = session.execute(text("""
        SELECT i.qty, i.price, p.title
        FROM order_items i
        LEFT JOIN offers f ON f.id = i.offer_id
        LEFT JOIN products p ON p.id = f.product_id AND p.tenant_id = i.tenant_id
        WHERE i.order_id = :order AND i.tenant_id = :tenant
        ORDER BY i.id
        LIMIT 81
    """), scope).all()
    delivery_fee = session.scalar(text("""
        SELECT (shipping->>'fee')::numeric FROM order_deliveries
        WHERE order_id = :order AND tenant_id = :tenant AND shipping->>'method' IN ('delivery', 'carrier')
    """), scope)
    receipt = legacy_port("payment", provider, persisted=provider is not None).adapter.format_payment_receipt(config, email, rows, total, currency, delivery_fee)
    try:
        session.execute(text("""
            INSERT INTO yookassa_payment_receipts (payment_id, order_id, tenant_id, receipt)
            VALUES (:payment, :order, :tenant, CAST(:receipt AS jsonb))
        """), {**scope, "receipt": json.dumps(receipt)})
    except SQLAlchemyError:
        # Database exceptions can include the bound JSON, including the contact.
        raise RuntimeError("receipt_snapshot_write_failed") from None


def load_receipt(session, *, tenant_id, order_id, payment_id):
    return session.scalar(text("""
        SELECT receipt FROM yookassa_payment_receipts
        WHERE tenant_id = :tenant AND order_id = :order AND payment_id = :payment
    """), {"tenant": tenant_id, "order": order_id, "payment": payment_id})


def record_registration(session, *, tenant_id, order_id, payment_id, status, provider):
    if status is None:
        return
    status = legacy_port("payment", provider, persisted=True).adapter.registration(status)
    if status is None:
        return
    session.execute(text("""
        INSERT INTO yookassa_payment_receipts (payment_id, order_id, tenant_id, registration_status)
        VALUES (:payment, :order, :tenant, :status)
        ON CONFLICT (payment_id) DO UPDATE SET registration_status = EXCLUDED.registration_status
        WHERE yookassa_payment_receipts.tenant_id = EXCLUDED.tenant_id
          AND yookassa_payment_receipts.order_id = EXCLUDED.order_id
          AND yookassa_payment_receipts.registration_status IS DISTINCT FROM 'succeeded'
          AND yookassa_payment_receipts.registration_status IS DISTINCT FROM 'canceled'
    """), {"tenant": tenant_id, "order": order_id, "payment": payment_id, "status": status})


def has_pending_registration(session, *, tenant_id, order_id, payment_id) -> bool:
    return session.scalar(text("""
        SELECT EXISTS (
            SELECT FROM yookassa_payment_receipts
            WHERE tenant_id = :tenant AND order_id = :order AND payment_id = :payment
              AND registration_status = 'pending'
        )
    """), {"tenant": tenant_id, "order": order_id, "payment": payment_id})


def finish_pending_registration(session, *, tenant_id, order_id, payment_id, status):
    if status not in {"succeeded", "canceled"}:
        return
    session.execute(text("""
        UPDATE yookassa_payment_receipts SET registration_status = :status
        WHERE tenant_id = :tenant AND order_id = :order AND payment_id = :payment
          AND registration_status = 'pending'
    """), {"tenant": tenant_id, "order": order_id, "payment": payment_id, "status": status})
