from datetime import timezone
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, ValidationError, model_validator
from sqlalchemy import text

from ..repositories.agent_stock import ON_PREM_MANUAL_CHECKOUT_PREFIX


Method = Literal["on_receipt", "bank_transfer"]
Version = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
Hours = Annotated[int, Field(strict=True, ge=1, le=720)]
Instruction = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]
Amount = Annotated[str, StringConstraints(pattern=r"^(?:0|[1-9][0-9]{0,9})\.[0-9]{2}$")]
Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]


class ReceiptSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool
    reserve_hours: Hours


class TransferSettings(ReceiptSettings):
    instructions: Instruction | None = None
    require_confirmation_before_packing: StrictBool


class PaymentSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    on_receipt: ReceiptSettings
    bank_transfer: TransferSettings

    @model_validator(mode="after")
    def available_method(self):
        if not self.on_receipt.enabled and not self.bank_transfer.enabled:
            raise ValueError("Enable at least one payment method")
        if self.bank_transfer.enabled and not self.bank_transfer.instructions:
            raise ValueError("Bank transfer instructions are required")
        return self


class PublishedSettings(PaymentSettings):
    version: Version


class SettingsUpdate(PaymentSettings):
    expected_version: Version


class PaymentConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: Amount
    currency: Currency


def payment_error(status, code):
    return HTTPException(status, detail={"code": code})


def settings(session, *, lock=False) -> PublishedSettings:
    lock_clause = " FOR SHARE" if lock else ""
    row = session.execute(text("""
        SELECT version, receipt_enabled, receipt_hours, transfer_enabled, transfer_hours,
               transfer_instructions, transfer_require_confirmation
        FROM on_prem_manual_payment_settings WHERE tenant_id='default'
    """ + lock_clause)).mappings().one_or_none()
    if row is not None:
        try:
            return PublishedSettings(
                version=row["version"], on_receipt={"enabled": row["receipt_enabled"], "reserve_hours": row["receipt_hours"]},
                bank_transfer={
                    "enabled": row["transfer_enabled"], "reserve_hours": row["transfer_hours"],
                    "instructions": row["transfer_instructions"],
                    "require_confirmation_before_packing": row["transfer_require_confirmation"],
                },
            )
        except ValidationError:
            pass
    raise payment_error(503, "manual_payment_settings_unavailable")


def publish_settings(session, update: SettingsUpdate) -> PublishedSettings:
    current = settings(session)
    if current.version != update.expected_version:
        raise payment_error(409, "manual_payment_settings_changed")
    if current.on_receipt == update.on_receipt and current.bank_transfer == update.bank_transfer:
        return current
    saved = session.execute(text("""
        UPDATE on_prem_manual_payment_settings SET version=version+1,
            receipt_enabled=:receipt_enabled, receipt_hours=:receipt_hours,
            transfer_enabled=:transfer_enabled, transfer_hours=:transfer_hours,
            transfer_instructions=:instructions, transfer_require_confirmation=:confirmation
        WHERE tenant_id='default' AND version=:version
        RETURNING version
    """), {
        "version": update.expected_version,
        "receipt_enabled": update.on_receipt.enabled, "receipt_hours": update.on_receipt.reserve_hours,
        "transfer_enabled": update.bank_transfer.enabled, "transfer_hours": update.bank_transfer.reserve_hours,
        "instructions": update.bank_transfer.instructions, "confirmation": update.bank_transfer.require_confirmation_before_packing,
    }).scalar_one_or_none()
    if saved is None:
        raise payment_error(409, "manual_payment_settings_changed")
    return PublishedSettings(version=saved, on_receipt=update.on_receipt, bank_transfer=update.bank_transfer)


def checkout_method(session, method: Method | None, version: int | None):
    current = settings(session, lock=True)
    if version != current.version and not (method is None and version is None and current.version == 1):
        raise payment_error(409, "manual_payment_settings_changed")
    selected = method or "on_receipt"
    option = current.bank_transfer if selected == "bank_transfer" else current.on_receipt
    if not option.enabled:
        raise payment_error(409, "manual_payment_method_unavailable")
    return selected, current.version, option


def record_snapshot(session, order_id, method, version, option, expiry, amount, currency):
    transfer = method == "bank_transfer"
    session.execute(text("""
        INSERT INTO on_prem_manual_payment_snapshots
            (tenant_id, order_id, method, settings_version, reserve_hours, reserve_until,
             instructions, require_confirmation_before_packing, amount, currency)
        VALUES ('default', :order, :method, :version, :hours, :expiry, :instructions, :require_confirmation, :amount, :currency)
    """), {
        "order": order_id, "method": method, "version": version, "hours": option.reserve_hours, "expiry": expiry,
        "instructions": option.instructions if transfer else None,
        "require_confirmation": option.require_confirmation_before_packing if transfer else False,
        "amount": amount, "currency": currency,
    })


def snapshot_for_hold(session, hold):
    if not hold or not (hold.checkout_key or "").startswith(ON_PREM_MANUAL_CHECKOUT_PREFIX):
        return None
    row = session.execute(text("""
        SELECT s.*, c.confirmed_at, c.key_sha256
        FROM on_prem_manual_payment_snapshots s
        LEFT JOIN on_prem_manual_payment_confirmations c USING (tenant_id, order_id)
        WHERE s.tenant_id=:tenant AND s.order_id=:order
    """), {"tenant": hold.tenant_id, "order": hold.order_id}).mappings().one_or_none()
    if row is None:
        raise payment_error(503, "manual_payment_snapshot_unavailable")
    return row


def can_confirm(order_status, hold, snapshot):
    if snapshot["confirmed_at"] is not None or snapshot["amount"] <= 0:
        return False
    return (
        (order_status == "new" and hold.state == "held" and not hold.due)
        or (order_status in {"packed", "shipped", "delivered"} and hold.state == "consumed")
    )


def record_confirmation(session, snapshot, actor, key_hash, payment):
    if snapshot["amount"] != Decimal(payment.amount) or snapshot["currency"] != payment.currency:
        raise payment_error(409, "manual_payment_amount_mismatch")
    if snapshot["confirmed_at"] is not None:
        if snapshot["key_sha256"] != key_hash:
            raise payment_error(409, "manual_payment_already_confirmed")
        return snapshot["confirmed_at"]
    return session.execute(text("""
        INSERT INTO on_prem_manual_payment_confirmations
            (tenant_id, order_id, actor_user_id, key_sha256, amount, currency)
        VALUES (:tenant, :order, :actor, :key, :amount, :currency)
        RETURNING confirmed_at
    """), {
        "tenant": snapshot["tenant_id"], "order": snapshot["order_id"], "actor": actor,
        "key": key_hash, "amount": snapshot["amount"], "currency": snapshot["currency"],
    }).scalar_one()


def payment_view(snapshot, hold, *, include_instructions=False):
    confirmed_at = snapshot["confirmed_at"]
    reservation_state = hold.state
    if hold.state == "held":
        reservation_state = "expired" if hold.due and confirmed_at is None else "active"
    result = {
        "method": snapshot["method"],
        "settings_version": snapshot["settings_version"],
        "reserve_hours": snapshot["reserve_hours"],
        "reserve_until": snapshot["reserve_until"].astimezone(timezone.utc).isoformat(),
        "reservation_state": reservation_state,
        "status": "confirmed" if confirmed_at is not None else "pending",
        "require_confirmation_before_packing": snapshot["require_confirmation_before_packing"],
        "amount": format(snapshot["amount"], ".2f"),
        "currency": snapshot["currency"],
        "confirmed_at": confirmed_at.astimezone(timezone.utc).isoformat() if confirmed_at is not None else None,
    }
    if include_instructions:
        result["instructions"] = snapshot["instructions"]
    return result
