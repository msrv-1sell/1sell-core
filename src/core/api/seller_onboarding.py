"""Self-service creation of a free SaaS shop and its managed address."""

import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Query, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import text

from ..db import session_scope
from ..mw.auth import SELLER_PREFIX
from ..mw.tenant import is_self_service_hostname, resolve_storefront_host, self_service_domain, storefront_tenant, verified_domains
from ..repositories.email_otps import EmailOtpsRepository
from ..repositories.email_outbox import EMAIL_LINK_TTLS, EmailOutboxRepository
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
    code: Annotated[str, StringConstraints(pattern=r"^[0-9]{4}$")]


class CreatedShop(Shop):
    hostname: str


def require_self_service() -> str:
    domain = self_service_domain()
    if domain is None:
        raise seller_error(404, "seller_self_service_unavailable")
    return domain


def lock_account(session, user_id: int) -> str:
    email = session.scalar(text("SELECT email FROM users WHERE id = :id FOR UPDATE"), {"id": user_id})
    if email is None:
        raise seller_error(401, "seller_login_required")
    return email


@router.get(ONBOARDING)
def onboarding_settings(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"domain": self_service_domain()}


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
def send_code(user_id: SellerUser, background: BackgroundTasks):
    require_self_service()
    mail_tenant = os.getenv("SAAS_SELF_SERVICE_MAIL_TENANT", "default")
    with session_scope(tenant_id=mail_tenant) as session:
        email = lock_account(session, user_id)
        if not session.scalar(text("SELECT enabled FROM tenants WHERE id = :id"), {"id": mail_tenant}):
            raise seller_error(503, "seller_verification_unavailable")
        now = datetime.now(timezone.utc)
        recent = session.scalar(text("SELECT max(created_at) FROM email_otps WHERE email = :email"), {"email": email})
        if recent and now - recent < timedelta(minutes=1):
            raise seller_error(429, "seller_verification_rate_limited")
        code = f"{secrets.randbelow(10000):04d}"
        EmailOtpsRepository(session).create(email, code, now + EMAIL_LINK_TTLS["signup_verification"])
        message = render_signup_verification("ru", code)
        email_id = EmailOutboxRepository(session).enqueue(
            email, message["subject"], message["body"], "ru", "signup_verification", priority=1,
        )
    background.add_task(_send_otp_email_sync, email_id, mail_tenant)
    return {"status": "queued"}


@router.post(ONBOARDING + "/shop", response_model=CreatedShop, status_code=201)
def create_shop(data: ShopRequest, user_id: SellerUser):
    domain = require_self_service()
    hostname = f"{data.slug}.{domain}"
    if not is_self_service_hostname(hostname) or hostname in verified_domains():
        raise seller_error(409, "seller_shop_address_unavailable")

    tenant_id = uuid4().hex
    with session_scope(tenant_id=tenant_id) as session:
        email = lock_account(session, user_id)
        existing = session.execute(text("""
            SELECT id AS tenant_id, name, storefront_hostname AS hostname, enabled FROM tenants
            WHERE self_service_owner_id = :user_id
        """), {"user_id": user_id}).mappings().one_or_none()
        if existing:
            if existing["enabled"] and existing["hostname"] == hostname and existing["name"] == data.name:
                return {**existing, "role": "owner"}
            raise seller_error(409, "seller_self_service_shop_exists")

        codes = EmailOtpsRepository(session)
        if not codes.get_valid(email, data.code):
            codes.decrement_attempts(email)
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
        codes.consume(email)
    return {"tenant_id": tenant_id, "name": data.name, "role": "owner", "hostname": hostname}
