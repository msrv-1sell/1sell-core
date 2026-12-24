"""Build and store private receipt data for sandbox payment dispatch."""

import json
from dataclasses import dataclass
from decimal import Decimal

from email_validator import EmailNotValidError, validate_email
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from . import refund_receipts
from .connectors.yookassa import YOOKASSA_TEST_PROVIDER_NAME


@dataclass(frozen=True)
class ReceiptConfig:
    vat_code: int
    payment_subject: str
    payment_mode: str
    delivery_vat_code: int | None = None

    @classmethod
    def from_profile(cls, value):
        required = {"mode", "vat_code", "payment_subject", "payment_mode"}
        if (
            not isinstance(value, dict)
            or not required <= value.keys() <= required | {"delivery_vat_code"}
            or value["mode"] != "with_payment"
            or type(value["vat_code"]) is not int
            or not 1 <= value["vat_code"] <= 12
            or value["payment_subject"] not in ("commodity", "excise")
            or value["payment_mode"] not in ("full_payment", "full_prepayment")
        ):
            raise ValueError("payment_provider_unavailable")
        delivery = value.get("delivery_vat_code")
        if "delivery_vat_code" in value and (type(delivery) is not int or not 1 <= delivery <= 12):
            raise ValueError("payment_provider_unavailable")
        return cls(value["vat_code"], value["payment_subject"], value["payment_mode"], delivery)


def reserve_receipt(session, config, *, tenant_id, order_id, payment_id, total, currency):
    scope = {"tenant": tenant_id, "order": order_id, "payment": payment_id}
    if config.receipt is None:
        if config.provider == YOOKASSA_TEST_PROVIDER_NAME and refund_receipts.enabled():
            session.execute(text("""
                INSERT INTO yookassa_payment_receipts (payment_id, order_id, tenant_id, receipt_disabled)
                VALUES (:payment, :order, :tenant, true)
            """), scope)
        return
    config = config.receipt
    email = session.scalar(text("""
        SELECT CASE WHEN o.user_id IS NULL THEN o.guest_email
                    WHEN u.is_confirmed THEN u.email END
        FROM orders o
        LEFT JOIN users u ON u.id::text = o.user_id
        WHERE o.id = :order AND o.tenant_id = :tenant
    """), scope)
    if not email:
        raise ValueError("receipt_data_unavailable")
    try:
        email = validate_email(email, check_deliverability=False, test_environment=True).normalized
    except EmailNotValidError:
        raise ValueError("receipt_data_unavailable") from None

    rows = session.execute(text("""
        SELECT i.qty, i.price, p.title
        FROM order_items i
        LEFT JOIN offers f ON f.id = i.offer_id
        LEFT JOIN products p ON p.id = f.product_id AND p.tenant_id = i.tenant_id
        WHERE i.order_id = :order AND i.tenant_id = :tenant
        ORDER BY i.id
        LIMIT 81
    """), scope).all()
    if currency != "RUB" or not total.is_finite() or total <= 0 or not 1 <= len(rows) <= 80:
        raise ValueError("receipt_data_unavailable")

    items = []
    position_sum = Decimal(0)
    for qty, price, title in rows:
        description = (title or "").strip()[:128]
        if (
            not description or qty is None or price is None
            or not qty.is_finite() or not price.is_finite() or qty <= 0 or price <= 0
        ):
            raise ValueError("receipt_data_unavailable")
        position_sum += qty * price
        items.append({
            "description": description,
            # The provider expects a JSON number. The stored quantity has at most three decimals.
            "quantity": float(qty),
            "amount": {"value": format(price, ".2f"), "currency": currency},
            "vat_code": config.vat_code,
            "payment_subject": config.payment_subject,
            "payment_mode": config.payment_mode,
        })
    delivery_fee = session.scalar(text("""
        SELECT (shipping->>'fee')::numeric FROM order_deliveries
        WHERE order_id = :order AND tenant_id = :tenant AND shipping->>'method' IN ('delivery', 'carrier')
    """), scope)
    if delivery_fee:
        if config.delivery_vat_code is None or len(items) == 80 or not delivery_fee.is_finite() or delivery_fee < 0:
            raise ValueError("receipt_data_unavailable")
        items.append({
            "description": "Доставка", "quantity": 1,
            "amount": {"value": format(delivery_fee, ".2f"), "currency": currency},
            "vat_code": config.delivery_vat_code, "payment_subject": "service", "payment_mode": config.payment_mode,
        })
        position_sum += delivery_fee
    if position_sum != total:
        raise ValueError("receipt_data_unavailable")

    receipt = {"customer": {"email": email}, "items": items}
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


def record_registration(session, *, tenant_id, order_id, payment_id, status):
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
