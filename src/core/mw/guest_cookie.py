from __future__ import annotations

from uuid import uuid4

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from ..services import saas_legal
from .tenant import integration_access_mode


class GuestCookieMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        if saas_legal.mode() != "pilot":
            return response
        already_issued = integration_access_mode() == "saas" and any(
            cookie.startswith("guest_token=") for cookie in response.headers.getlist("set-cookie")
        )
        if not request.cookies.get("guest_token") and not already_issued:
            token = uuid4().hex
            # HttpOnly, Secure, SameSite=lax as per PLAN-CORE-067
            response.set_cookie(
                key="guest_token",
                value=token,
                httponly=True,
                secure=True,
                samesite="lax",
                path="/",
            )
        return response


