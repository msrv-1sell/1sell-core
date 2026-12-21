"""Seller authorization and invitations within an explicit shop scope."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from secrets import token_urlsafe
from typing import Literal

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..mw.tenant import on_prem_checkout_enabled
Role = Literal["owner", "staff"]
Operation = Literal[
    "catalog.read", "catalog.write", "orders.read", "orders.write",
    "data.export", "domains.manage", "integrations.manage", "billing.manage", "staff.manage", "sale.manage",
    "appearance.read", "appearance.write", "appearance.publish",
]
STAFF_OPERATIONS: tuple[Operation, ...] = ("catalog.read", "catalog.write", "orders.read", "orders.write")
ROLE_OPERATIONS: dict[Role, tuple[Operation, ...]] = {
    "staff": STAFF_OPERATIONS,
    "owner": STAFF_OPERATIONS + (
        "data.export", "domains.manage", "integrations.manage", "billing.manage", "staff.manage", "sale.manage",
        "appearance.read", "appearance.write", "appearance.publish",
    ),
}
INVITATION_TTL = timedelta(hours=24)
MANUAL_PAYMENT_CONFIRM = "orders.manual_payment.confirm"


def manual_payment_capabilities(tenant_id: str, role: Role) -> dict[str, bool]:
    return {MANUAL_PAYMENT_CONFIRM: tenant_id == "default" and role == "owner" and on_prem_checkout_enabled()}


def seller_error(status: int, code: str) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": code})


def list_shops(session: Session, user_id: int):
    session.execute(
        text("SELECT set_config('app.seller_user_id', :user_id, true)"),
        {"user_id": str(user_id)},
    )
    return session.execute(text("""
        SELECT t.id AS tenant_id, t.name, m.role
        FROM seller_memberships m JOIN tenants t ON t.id = m.tenant_id
        WHERE m.user_id = :user_id AND m.revoked_at IS NULL AND t.enabled
        ORDER BY t.id
    """), {"user_id": user_id}).mappings().all()


def require_membership(
    session: Session, tenant_id: str, user_id: int, operation: Operation | None = None,
):
    shop = session.execute(text("""
        SELECT t.id AS tenant_id, t.name, m.role
        FROM seller_memberships m JOIN tenants t ON t.id = m.tenant_id
        WHERE m.tenant_id = :tenant_id AND m.user_id = :user_id
          AND m.revoked_at IS NULL AND t.enabled
    """), {"tenant_id": tenant_id, "user_id": user_id}).mappings().one_or_none()
    if shop is None or shop["role"] not in ROLE_OPERATIONS:
        raise seller_error(403, "seller_membership_required")
    if operation is not None and operation not in ROLE_OPERATIONS[shop["role"]]:
        raise seller_error(403, "seller_operation_forbidden")
    return shop


def lock_active_shop(session: Session, tenant_id: str) -> None:
    # Serialize membership changes with each other and with tenant deactivation.
    enabled = session.scalar(
        text("SELECT enabled FROM tenants WHERE id = :tenant_id FOR UPDATE"),
        {"tenant_id": tenant_id},
    )
    if not enabled:
        raise seller_error(404, "active_shop_required")


def require_no_owner(session: Session, tenant_id: str) -> None:
    if session.scalar(text("""
        SELECT EXISTS (
            SELECT FROM seller_memberships WHERE tenant_id = :tenant_id AND role = 'owner'
        )
    """), {"tenant_id": tenant_id}):
        raise seller_error(409, "seller_owner_exists")


def issue_invitation(session: Session, tenant_id: str, email: str, role: Role):
    token = token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + INVITATION_TTL
    session.execute(text("""
        INSERT INTO seller_invitations (tenant_id, token_hash, email, role, expires_at)
        VALUES (:tenant_id, :token_hash, :email, :role, :expires_at)
    """), {
        "tenant_id": tenant_id, "token_hash": sha256(token.encode()).hexdigest(),
        "email": email, "role": role, "expires_at": expires_at,
    })
    return {"tenant_id": tenant_id, "role": role, "token": token, "expires_at": expires_at}


def accept_invitation(session: Session, tenant_id: str, user_id: int, token: str):
    lock_active_shop(session, tenant_id)
    params = {"tenant_id": tenant_id, "token_hash": sha256(token.encode()).hexdigest()}
    invitation = session.execute(text("""
        SELECT email, role, expires_at, accepted_at
        FROM seller_invitations WHERE tenant_id = :tenant_id AND token_hash = :token_hash
        FOR UPDATE
    """), params).mappings().one_or_none()
    if invitation is None:
        raise seller_error(404, "seller_invitation_not_found")
    email = session.scalar(text("""
        SELECT email FROM users WHERE id = :user_id AND is_confirmed FOR SHARE
    """), {"user_id": user_id})
    if email is None or email != invitation["email"]:
        raise seller_error(403, "seller_invitation_email_mismatch")
    if invitation["accepted_at"] is not None:
        raise seller_error(409, "seller_invitation_used")
    now = datetime.now(timezone.utc)
    if invitation["expires_at"] <= now:
        raise seller_error(410, "seller_invitation_expired")
    if invitation["role"] == "owner":
        require_no_owner(session, tenant_id)

    role = session.scalar(text("""
        INSERT INTO seller_memberships (tenant_id, user_id, role)
        VALUES (:tenant_id, :user_id, :role)
        ON CONFLICT (tenant_id, user_id) DO NOTHING
        RETURNING role
    """), {"tenant_id": tenant_id, "user_id": user_id, "role": invitation["role"]})
    if role is None:
        raise seller_error(409, "seller_membership_exists")
    session.execute(text("""
        UPDATE seller_invitations SET accepted_at = :now
        WHERE tenant_id = :tenant_id AND token_hash = :token_hash
    """), {**params, "now": now})


def revoke_staff(session: Session, tenant_id: str, user_id: int) -> None:
    revoked = session.scalar(text("""
        UPDATE seller_memberships SET revoked_at = clock_timestamp()
        WHERE tenant_id = :tenant_id AND user_id = :user_id AND role = 'staff' AND revoked_at IS NULL
        RETURNING user_id
    """), {"tenant_id": tenant_id, "user_id": user_id})
    if revoked is None:
        raise seller_error(404, "active_staff_not_found")


def list_staff(session: Session, tenant_id: str):
    return session.execute(text("""
        SELECT m.user_id, u.email, m.revoked_at
        FROM seller_memberships m JOIN users u ON u.id = m.user_id
        WHERE m.tenant_id = :tenant_id AND m.role = 'staff'
        ORDER BY m.user_id
    """), {"tenant_id": tenant_id}).mappings().all()
