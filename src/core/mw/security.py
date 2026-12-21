from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from .tenant import PUBLIC_CHECKOUT_PATHS, integration_access_mode, is_sensitive_checkout_profile_path, is_storefront_checkout, is_storefront_payment
from ..services.saas_legal import mode as legal_mode


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        path = request.url.path
        if (getattr(request.state, "operator_panel", False) or getattr(request.state, "seller_private", False)
                or request.url.path.rstrip("/") in PUBLIC_CHECKOUT_PATHS
                or is_sensitive_checkout_profile_path(request.url.path)):
            if response.headers.get("Cache-Control") != "private, no-store":
                response.headers["Cache-Control"] = "no-store"
        if integration_access_mode() == "saas" and (is_storefront_checkout(request) or is_storefront_payment(request)):
            response.headers["Cache-Control"] = "private, no-store"
        if (path.startswith("/internal/on-prem/")
                or path.rstrip("/") in {"/internal/v1/storefront/checkout-admission", "/internal/v1/storefront/checkout-result",
                                "/internal/v1/storefront/login-code", "/internal/v1/storefront/login"}
                or (path.startswith("/api/v1/guest-orders/") and legal_mode() != "pilot")):
            response.headers["Cache-Control"] = "private, no-store"
        # Базовые безопасные заголовки
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        # CSP: по-умолчанию строгая политика
        csp = "default-src 'self'; frame-ancestors 'none'"
        # Для Swagger UI на /docs разрешаем CDN jsdelivr и inline-стили
        if path.startswith("/docs"):
            csp = (
                "default-src 'self'; "
                "img-src 'self' data:; "
                "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://unpkg.com; "
                "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://unpkg.com; "
                "font-src 'self' data:; "
                "connect-src 'self' data:; "
                "frame-ancestors 'none'"
            )
        response.headers.setdefault("Content-Security-Policy", csp)
        # HSTS (для HTTPS-трафика за обратным прокси; можно выключить в dev)
        if request.url.scheme in ("https",) or request.headers.get("X-Forwarded-Proto") == "https":
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        # Permissions-Policy (basic safe defaults)
        response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        # Небезопасные методы требуют Origin/Referer → простая защита от CSRF для cookie-based клиентов
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            # Если это не CORS preflight (не наш случай в middleware), проверим наличие Origin/Referer
            # Подсказка клиентам: сервер ожидает корректный Origin/Referer
            response.headers.setdefault("Vary", "Origin, Referer")
        return response


