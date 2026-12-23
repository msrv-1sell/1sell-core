"""Self-service creation of a free SaaS shop and its managed address."""

import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Query, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from ..db import session_scope
from ..mw.auth import SELLER_PREFIX
from ..mw.tenant import (
    integration_access_mode,
    is_self_service_hostname,
    is_studio_license_hostname,
    resolve_storefront_host,
    self_service_domain,
    storefront_tenant,
    verified_domains,
)
from ..repositories.email_otps import EmailOtpsRepository
from ..repositories.email_outbox import EMAIL_LINK_TTLS, EmailOutboxRepository
from ..services import saas_legal
from ..services.email_templates import render_signup_verification
from ..services.seller_memberships import seller_error
from .auth import _send_otp_email_sync
from .seller_memberships import SellerUser, Shop

router = APIRouter(tags=["seller"])
ONBOARDING = SELLER_PREFIX + "/onboarding"


class ShopRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    slug: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")]
    code: Annotated[str, StringConstraints(pattern=r"^(?:[0-9]{4}|[0-9]{6})$")]
    legal: saas_legal.Acceptance | None = None


class CodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    legal: saas_legal.Acceptance | None = None


class CreatedShop(Shop):
    hostname: str


def require_self_service() -> str:
    domain = self_service_domain()
    if domain is None:
        raise seller_error(404, "seller_self_service_unavailable")
    return domain


def lock_account(session, user_id: int):
    account = session.execute(text("SELECT email, is_confirmed FROM users WHERE id = :id FOR UPDATE"),
                              {"id": user_id}).mappings().one_or_none()
    if account is None:
        raise seller_error(401, "seller_login_required")
    return account


def existing_shop(session, user_id):
    return session.execute(text("""
        SELECT id AS tenant_id, name, storefront_hostname AS hostname, enabled FROM tenants
        WHERE self_service_owner_id = :user_id
    """), {"user_id": user_id}).mappings().one_or_none()


def check_admission(user_id, confirmed, acceptance, domain, *, slug=None):
    snapshot = saas_legal.approved_snapshot(user_id) if confirmed else None
    if snapshot is None:
        raise seller_error(403, "seller_legal_unavailable")
    admission = snapshot["admission"]
    if admission["hostname"] != f"{admission['slug']}.{domain}" or (slug is not None and admission["slug"] != slug):
        raise seller_error(403, "seller_legal_unavailable")
    fields = saas_legal.display_fields(snapshot)
    saas_legal.require_acceptance(acceptance, fields["version"], fields["sha256"])
    return snapshot, fields["sha256"]


@router.get(ONBOARDING)
def onboarding_settings(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"domain": self_service_domain()}


@router.get(ONBOARDING + "/legal", response_model=saas_legal.Status, include_in_schema=False)
def onboarding_legal(response: Response, user_id: SellerUser):
    response.headers["Cache-Control"] = "no-store"
    mode = saas_legal.mode()
    result = saas_legal.Status(required=mode != "pilot")
    if integration_access_mode() != "saas":
        return result
    with session_scope(tenant_id="") as session:
        existing = existing_shop(session, user_id)
        confirmed = session.scalar(text("SELECT is_confirmed FROM users WHERE id=:id"), {"id": user_id})
    if existing is not None:
        with session_scope(tenant_id=existing["tenant_id"]) as session:
            result.receipt = saas_legal.read_receipt(session, existing["tenant_id"], user_id)
        return result
    snapshot = saas_legal.approved_snapshot(user_id) if confirmed and mode == "required" else None
    domain = self_service_domain()
    if domain and snapshot is not None:
        hostname = snapshot["admission"]["hostname"]
        if (hostname == f"{snapshot['admission']['slug']}.{domain}"
                and is_self_service_hostname(hostname) and hostname not in verified_domains()):
            return saas_legal.Status(required=True, eligible=True, **saas_legal.display_fields(snapshot))
    return result


@router.get("/internal/v1/storefront", include_in_schema=False)
def internal_storefront(request: Request):
    if self_service_domain() is None or storefront_tenant(request) is None:
        raise seller_error(403, "storefront_not_found")
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.get("/internal/v1/storefront/lookup", include_in_schema=False)
def internal_storefront_lookup(response: Response, hostname: Annotated[str, Query(max_length=253)]):
    response.headers["Cache-Control"] = "no-store"
    if self_service_domain() is None:
        raise seller_error(403, "storefront_not_found")
    tenant_id = resolve_storefront_host(hostname)
    if tenant_id is None:
        raise seller_error(403, "storefront_not_found")
    return {"tenant_id": tenant_id}


@router.post(ONBOARDING + "/code", status_code=202)
def send_code(user_id: SellerUser, background: BackgroundTasks, data: CodeRequest | None = None):
    domain = require_self_service()
    mode = saas_legal.mode()
    if mode == "invalid":
        raise seller_error(403, "seller_legal_unavailable")
    acceptance = data.legal if data else None
    saas_legal.reject_draft_acceptance(acceptance)
    mail_tenant = os.getenv("SAAS_SELF_SERVICE_MAIL_TENANT", "default")
    with session_scope(tenant_id=mail_tenant) as session:
        account = lock_account(session, user_id)
        email = account["email"]
        if mode == "required":
            snapshot, _ = check_admission(user_id, account["is_confirmed"], acceptance, domain)
            hostname = snapshot["admission"]["hostname"]
            if not is_self_service_hostname(hostname) or hostname in verified_domains() or existing_shop(session, user_id):
                raise seller_error(403, "seller_legal_unavailable")
        if not session.scalar(text("SELECT enabled FROM tenants WHERE id = :id"), {"id": mail_tenant}):
            raise seller_error(503, "seller_verification_unavailable")
        now = datetime.now(timezone.utc)
        if mode == "required":
            binding = saas_legal.challenge_binding(user_id, email, acceptance)
            code = saas_legal.issue_challenge(session, user_id, binding, now)
            template = saas_legal.OTP_PURPOSE
            message = {"subject": "Код открытия магазина", "body": f"Код подтверждения открытия магазина: {code}"}
        else:
            recent = session.scalar(text("SELECT max(created_at) FROM email_otps WHERE email = :email"), {"email": email})
            if recent and now - recent < timedelta(minutes=1):
                raise seller_error(429, "seller_verification_rate_limited")
            code = f"{secrets.randbelow(10000):04d}"
            template = "signup_verification"
            EmailOtpsRepository(session).create(email, code, now + EMAIL_LINK_TTLS[template])
            message = render_signup_verification("ru", code)
        try:
            email_id = EmailOutboxRepository(session).enqueue(
                email, message["subject"], message["body"], "ru", template, priority=1,
            )
        except SQLAlchemyError:
            # A database exception can contain parameters, including the message and code.
            raise seller_error(503, "seller_verification_unavailable") from None
    background.add_task(_send_otp_email_sync, email_id, mail_tenant)
    return {"status": "queued"}


@router.post(ONBOARDING + "/shop", response_model=CreatedShop, status_code=201)
def create_shop(data: ShopRequest, user_id: SellerUser):
    domain = require_self_service()
    mode = saas_legal.mode()
    if mode == "invalid":
        raise seller_error(403, "seller_legal_unavailable")
    saas_legal.reject_draft_acceptance(data.legal)
    hostname = f"{data.slug}.{domain}"
    valid_hostname = is_self_service_hostname(hostname) and hostname not in verified_domains()
    if mode == "pilot" and not valid_hostname:
        raise seller_error(409, "seller_shop_address_unavailable")

    tenant_id = uuid4().hex
    with session_scope(tenant_id=tenant_id) as session:
        account = lock_account(session, user_id)
        email = account["email"]
        existing = existing_shop(session, user_id)
        if existing:
            if existing["enabled"] and existing["hostname"] == hostname and existing["name"] == data.name:
                if is_studio_license_hostname(hostname):
                    raise seller_error(409, "seller_shop_address_unavailable")
                if mode == "required":
                    session.execute(text("SELECT set_config('app.tenant_id', :tenant, true)"), {"tenant": existing["tenant_id"]})
                    receipt = saas_legal.read_receipt(session, existing["tenant_id"], user_id)
                    if receipt is None:
                        raise seller_error(403, "seller_legal_unavailable")
                    saas_legal.require_acceptance(data.legal, receipt.version, receipt.sha256)
                return {**existing, "role": "owner"}
            raise seller_error(409, "seller_self_service_shop_exists")

        if mode == "required":
            snapshot, digest = check_admission(user_id, account["is_confirmed"], data.legal, domain, slug=data.slug)
            if not valid_hostname:
                raise seller_error(409, "seller_shop_address_unavailable")
            binding = saas_legal.challenge_binding(user_id, email, data.legal)
            valid_code = len(data.code) == 6 and saas_legal.verify_challenge(
                session, user_id, binding, data.code, datetime.now(timezone.utc),
            )
        else:
            if len(data.code) != 4:
                raise seller_error(422, "seller_verification_code_invalid")
            codes = EmailOtpsRepository(session)
            valid_code = codes.get_valid(email, data.code)
            if not valid_code:
                codes.decrement_attempts(email)
        if not valid_code:
            session.commit()
            raise seller_error(422, "seller_verification_code_invalid")

        created = session.scalar(text("""
            INSERT INTO tenants (id, name, storefront_hostname, self_service_owner_id)
            VALUES (:tenant, :name, :host, :user_id)
            ON CONFLICT (storefront_hostname) DO NOTHING RETURNING id
        """), {"tenant": tenant_id, "name": data.name, "host": hostname, "user_id": user_id})
        if created is None:
            raise seller_error(409, "seller_shop_address_unavailable")
        session.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:tenant, :user_id, 'owner')
        """), {"tenant": tenant_id, "user_id": user_id})
        if mode == "required":
            saas_legal.record_receipt(session, tenant_id, user_id, snapshot, digest)
            saas_legal.consume_challenge(session, user_id)
        else:
            codes.consume(email)
    return {"tenant_id": tenant_id, "name": data.name, "role": "owner", "hostname": hostname}
