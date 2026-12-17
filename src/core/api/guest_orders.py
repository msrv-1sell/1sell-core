from __future__ import annotations

import secrets
from typing import Optional
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Header, Request, Response
from pydantic import BaseModel, Field, EmailStr
from sqlalchemy import MetaData, Table, insert, select, update

from ..db import session_scope
from ..mw.tenant import get_tenant_id
from ..repositories.email_outbox import EMAIL_LINK_TTLS, EmailOutboxRepository
from ..services.email_templates import render_guest_order_link
from ..services.saas_legal import require_store_policy
from .sale_terms import ORDER_ACCEPTANCE_HEADERS, SaleTermsRepository, set_acceptance_version


router = APIRouter(tags=["guest-orders"])


class GuestOrderLinkRequest(BaseModel):
    order_id: str = Field(min_length=1, max_length=64)
    email: EmailStr
    phone: Optional[str] = Field(None, max_length=20)


class GuestOrderLinkResponse(BaseModel):
    order_id: str
    access_token: str
    expires_at: str
    magic_link: str


class GuestOrderAccessRequest(BaseModel):
    access_token: str


class GuestOrderInfo(BaseModel):
    order_id: str
    status: str
    total: float | None
    created_at: str | None
    items: list[dict]
    payment_status: str | None
    payment_url: str | None


class GuestOrderAccessTable:
    """Таблица для хранения токенов доступа к гостевым заказам"""

    def __init__(self, session):
        self.session = session
        md = MetaData()
        self._table = Table("guest_order_access", md, autoload_with=session.bind)

    def create_access_token(
        self, order_id: str, email: str, expires_at: datetime
    ) -> str:
        """Создаёт токен доступа к гостевому заказу"""
        access_token = secrets.token_urlsafe(32)

        self.session.execute(
            insert(self._table).values(
                access_token=access_token,
                order_id=order_id,
                email=email,
                expires_at=expires_at,
                created_at=datetime.now(timezone.utc),
                used_at=None,
            )
        )

        return access_token

    def get_valid_token(self, access_token: str) -> dict | None:
        """Получает валидный токен доступа"""
        now = datetime.now(timezone.utc)

        row = (
            self.session.execute(
                select(self._table).where(
                    self._table.c.access_token == access_token,
                    self._table.c.expires_at > now,
                    self._table.c.used_at.is_(None),
                )
            )
            .mappings()
            .first()
        )

        return dict(row) if row else None

    def mark_token_used(self, access_token: str) -> None:
        """Отмечает токен как использованный"""
        now = datetime.now(timezone.utc)
        self.session.execute(
            update(self._table)
            .where(self._table.c.access_token == access_token)
            .values(used_at=now)
        )


@router.post(
    "/guest-orders/{order_id}/access-link",
    response_model=GuestOrderLinkResponse,
    summary="Create guest order access link / Создать ссылку доступа к гостевому заказу",
    description=(
        "English: Creates a magic link for guest to access their order status.\n\n"
        "Русский: Создаёт magic-link для гостя для доступа к статусу заказа."
    ),
    responses={
        200: {"description": "Access link created"},
        404: {"description": "Order not found"},
        409: {"description": "Order already has access link"},
    },
)
def create_guest_order_access_link(
    order_id: str,
    req: GuestOrderLinkRequest,
    request: Request,
    accept_language: Optional[str] = Header(default=None, alias="Accept-Language"),
):
    """Создаёт magic-link для доступа к гостевому заказу"""

    with session_scope() as s:
        md = MetaData()
        t_orders = Table("orders", md, autoload_with=s.bind)
        guest_access = GuestOrderAccessTable(s)

        # Проверяем существование заказа
        order_row = (
            s.execute(t_orders.select().where(t_orders.c.id == order_id))
            .mappings()
            .first()
        )
        if not order_row:
            raise HTTPException(
                status_code=404,
                detail={"code": "order_not_found", "message": "Order not found"},
            )

        # Проверяем, что это гостевой заказ (нет user_id)
        if order_row.get("user_id"):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "not_guest_order",
                    "message": "This is not a guest order",
                },
            )

        # Проверяем, что email совпадает с заказом
        if order_row.get("guest_email") and order_row["guest_email"] != str(req.email):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "email_mismatch",
                    "message": "Email does not match order",
                },
            )

        require_store_policy(order_row["tenant_id"])
        # Создаём токен доступа (действует 30 дней)
        expires_at = datetime.now(timezone.utc) + EMAIL_LINK_TTLS["guest_order_link"]
        access_token = guest_access.create_access_token(
            order_id, str(req.email), expires_at
        )

        # Определяем язык для email
        if accept_language:
            loc = accept_language.split(",")[0].split("-")[0]
        else:
            loc = (
                request.headers.get("accept-language", "en").split(",")[0].split("-")[0]
            )

        # Формируем magic-link
        base_url = request.base_url
        magic_link = f"{base_url}guest-orders/{order_id}?token={access_token}"

        # Отправляем email с magic-link
        try:
            tpl = render_guest_order_link(loc, order_id, magic_link)
            EmailOutboxRepository(s).enqueue(
                str(req.email),
                tpl["subject"],
                tpl["body"],
                loc,
                "guest_order_link",
                {"order_id": order_id, "magic_link": magic_link},
            )
        except Exception:
            # В случае ошибки отправки email, всё равно возвращаем ссылку
            pass

        s.commit()

        return GuestOrderLinkResponse(
            order_id=order_id,
            access_token=access_token,
            expires_at=expires_at.isoformat(),
            magic_link=magic_link,
        )


@router.get(
    "/guest-orders/{order_id}",
    operation_id="getGuestOrderInfo",
    response_model=GuestOrderInfo,
    summary="Get guest order info / Получить информацию о гостевом заказе",
    description=(
        "English: Returns guest order information using access token.\n\n"
        "Русский: Возвращает информацию о гостевом заказе используя токен доступа."
    ),
    responses={
        200: {"description": "Order info returned", "headers": ORDER_ACCEPTANCE_HEADERS},
        401: {"description": "Invalid or expired token"},
        404: {"description": "Order not found"},
    },
)
def get_guest_order_info(
    order_id: str,
    token: str,
    response: Response,
):
    """Получает информацию о гостевом заказе по токену доступа"""

    tenant_id = get_tenant_id()
    with session_scope() as s:
        md = MetaData()
        t_orders = Table("orders", md, autoload_with=s.bind)
        t_order_items = Table("order_items", md, autoload_with=s.bind)
        t_payments = Table("payments", md, autoload_with=s.bind)
        guest_access = GuestOrderAccessTable(s)

        # Проверяем токен доступа
        token_data = guest_access.get_valid_token(token)
        if not token_data:
            raise HTTPException(
                status_code=401,
                detail={
                    "code": "invalid_token",
                    "message": "Invalid or expired access token",
                },
            )

        # Проверяем, что токен соответствует заказу
        if token_data["order_id"] != order_id:
            raise HTTPException(
                status_code=401,
                detail={
                    "code": "token_mismatch",
                    "message": "Token does not match order",
                },
            )

        # Получаем информацию о заказе
        order_row = (
            s.execute(t_orders.select().where(t_orders.c.id == order_id, t_orders.c.tenant_id == tenant_id))
            .mappings()
            .first()
        )
        if not order_row:
            raise HTTPException(
                status_code=404,
                detail={"code": "order_not_found", "message": "Order not found"},
            )

        # Получаем позиции заказа
        items_rows = (
            s.execute(
                t_order_items.select().where(t_order_items.c.order_id == order_id)
            )
            .mappings()
            .all()
        )

        items = []
        for item_row in items_rows:
            items.append(
                {
                    "offer_id": item_row["offer_id"],
                    "qty": float(item_row["qty"]),
                    "price": float(item_row["price"]) if item_row["price"] else None,
                }
            )

        # Получаем информацию о платеже
        payment_row = (
            s.execute(
                t_payments.select()
                .where(t_payments.c.order_id == order_id)
                .order_by(t_payments.c.created_at.desc())
                .limit(1)
            )
            .mappings()
            .first()
        )

        payment_status = None
        payment_url = None
        if payment_row:
            payment_status = payment_row["status"]
            if payment_status in {"pending", "requires_action"}:
                payment_url = f"/payments/{payment_row['id']}/pay"

        # Отмечаем токен как использованный (опционально, можно оставить для повторного использования)
        # guest_access.mark_token_used(token)

        result = GuestOrderInfo(
            order_id=order_id,
            status=order_row["status"],
            total=float(order_row["total"]) if order_row["total"] else None,
            created_at=order_row["created_at"].isoformat()
            if order_row["created_at"]
            else None,
            items=items,
            payment_status=payment_status,
            payment_url=payment_url,
        )
        acceptance = SaleTermsRepository(s, tenant_id).find(order_id=order_id)
    response.headers["Cache-Control"] = "private, no-store"
    if acceptance is not None:
        set_acceptance_version(response, acceptance.version)
    return result


@router.post(
    "/guest-orders/{order_id}/verify-access",
    summary="Verify guest order access / Проверить доступ к гостевому заказу",
    description=(
        "English: Verifies access token for guest order.\n\n"
        "Русский: Проверяет токен доступа к гостевому заказу."
    ),
    responses={
        200: {"description": "Access verified"},
        401: {"description": "Invalid token"},
    },
)
def verify_guest_order_access(
    order_id: str,
    req: GuestOrderAccessRequest,
):
    """Проверяет токен доступа к гостевому заказу"""

    with session_scope() as s:
        guest_access = GuestOrderAccessTable(s)

        # Проверяем токен доступа
        token_data = guest_access.get_valid_token(req.access_token)
        if not token_data or token_data["order_id"] != order_id:
            raise HTTPException(
                status_code=401,
                detail={
                    "code": "invalid_token",
                    "message": "Invalid or expired access token",
                },
            )

        return {"status": "verified", "order_id": order_id}
