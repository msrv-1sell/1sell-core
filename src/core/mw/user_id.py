from __future__ import annotations

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response
from typing import Callable

from ..admin import OPERATOR_PATHS
from ..repositories.access_tokens import AccessTokensRepository
from ..db import session_scope
from .auth import BILLING_PREFIX, SELLER_PREFIX, is_buyer_order_request
from .tenant import ON_PREM_CHECKOUT_PATH, integration_access_mode, is_storefront_checkout, is_storefront_payment


class UserIdMiddleware(BaseHTTPMiddleware):
    """Middleware для установки заголовка X-User-Id на основе access токена"""

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        path = request.url.path
        if (
            getattr(request.state, "integration_tenant_id", None) is not None
            or path.rstrip("/") == ON_PREM_CHECKOUT_PATH
            or path.rstrip("/") in OPERATOR_PATHS
            or path.rstrip("/") == "/api/v1/account/addresses"
            or path.startswith("/api/v1/account/addresses/")
            or path.startswith(("/api/v1/agent-checkout/", BILLING_PREFIX + "/", SELLER_PREFIX + "/"))
            or is_buyer_order_request(request)
            or (integration_access_mode() == "saas" and is_storefront_payment(request))
            or (integration_access_mode() == "saas" and is_storefront_checkout(request))
        ):
            return await call_next(request)

        # Проверяем, есть ли Authorization заголовок
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.replace("Bearer ", "")

            try:
                with session_scope() as s:
                    access_tokens = AccessTokensRepository(s)
                    token_data = access_tokens.get_valid(token)

                    if token_data:
                        # Устанавливаем заголовок X-User-Id
                        request.headers.__dict__["_list"].append(
                            (b"x-user-id", str(token_data["user_id"]).encode())
                        )
            except Exception:
                # Игнорируем ошибки - возможно, токен невалидный
                pass

        response = await call_next(request)
        return response
