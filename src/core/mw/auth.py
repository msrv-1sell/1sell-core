from __future__ import annotations

import os

from starlette.concurrency import run_in_threadpool

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ..admin import OPERATOR_PATHS
from ..db import session_scope
from ..repositories.api_keys import ApiKeysRepository
from ..services.one_c_exchange import OPERATIONS, record_exchange
from .tenant import (
    PUBLIC_CHECKOUT_PATHS,
    STOREFRONT_MCP_PATH,
    integration_access_mode,
    is_storefront_checkout,
    is_storefront_payment,
    on_prem_checkout_enabled,
)


SELLER_PREFIX = "/api/v1/seller"
BILLING_PREFIX = "/internal/v1/billing"
JOBS_PREFIX = "/internal/v1/jobs"
INTEGRATION_ORDERS_PATH = "/api/v1/integrations/orders"


def _load_keys() -> dict[str, str]:
    # формат: API_KEYS="key1:read,key2:write,key3:readwrite"
    raw = os.getenv("API_KEYS", "")
    result: dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            k, role = part.split(":", 1)
        else:
            k, role = part, "read"
        result[k.strip()] = role.strip()
    return result


def _required_role_for_path(method: str, path: str) -> str:
    # простое правило: всё, что не GET — требует write
    return "read" if method.upper() == "GET" else "write"


def is_buyer_order_request(request: Request) -> bool:
    path = request.url.path.removesuffix("/")
    prefix = "/api/v1/orders/"
    if request.method == "POST" and path.startswith(prefix):
        order_id, _, operation = path.removeprefix(prefix).partition("/")
        return bool(order_id) and operation == "cancel"
    if request.method != "GET":
        return False
    if path == "/api/v1/account/orders":
        return True
    order_id = path.removeprefix(prefix)
    return (
        path.startswith(prefix)
        and bool(order_id)
        and "/" not in order_id
        and order_id not in {"export", "export:enqueue", "statuses:batch"}
    )


def _active_binding(token: str):
    with session_scope(tenant_id="") as session:
        return ApiKeysRepository.active_binding_details(session, token)


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path
        bound_only = path.rstrip("/") == INTEGRATION_ORDERS_PATH
        mode = integration_access_mode()
        keys = _load_keys() if mode == "on-prem" else {}
        protected_checkout = is_storefront_checkout(request) and on_prem_checkout_enabled()
        if protected_checkout:
            credentials = request.headers.getlist("Authorization")
            if credentials and (len(credentials) != 1 or not credentials[0].strip()):
                return JSONResponse(status_code=401, content={"error": {"code": "unauthorized", "message": "invalid_token"}})
        if mode == "on-prem" and not keys and not bound_only:
            return await call_next(request)

        if (
            path.rstrip("/") in ("/healthz", "/readyz", "/metrics", "/docs", "/redoc", "/openapi.json", "/favicon.ico", "/mcp")
            or path.rstrip("/") in OPERATOR_PATHS
            or path == STOREFRONT_MCP_PATH
            or path.startswith("/docs/")
            or path.startswith("/api/v1/catalog/")
            or (mode == "saas" and path.startswith("/media/"))
            or path.rstrip("/") == "/api/v1/account/addresses"
            or path.startswith("/api/v1/account/addresses/")
            or path.startswith(("/api/v1/auth/", SELLER_PREFIX + "/"))
            or path.startswith(("/api/v1/agent-checkout/", "/api/v1/assistant/"))
            or is_buyer_order_request(request)
            or (mode == "saas" and is_storefront_payment(request))
            or path.startswith("/api/v1/cart")
            or path.startswith("/api/v1/meta/")
            or path.rstrip("/") in PUBLIC_CHECKOUT_PATHS
            or path.startswith("/api/v1/utils/address/")
            or path.startswith("/internal/")
        ):
            return await call_next(request)

        required = _required_role_for_path(request.method, path)
        auth = request.headers.get("Authorization", "")
        checkout = mode == "saas" and is_storefront_checkout(request)
        if (checkout or protected_checkout) and not auth:
            return await call_next(request)
        if not auth.startswith("Bearer "):
            return JSONResponse(status_code=401, content={"error": {"code": "unauthorized", "message": "missing_bearer"}})
        token = auth[7:]
        if protected_checkout and not token:
            return JSONResponse(status_code=401, content={"error": {"code": "unauthorized", "message": "invalid_token"}})
        binding = None
        if mode == "saas" or bound_only:
            binding = await run_in_threadpool(_active_binding, token)
            if checkout and binding is None:
                return await call_next(request)
            role = binding.role if binding else None
        else:
            role = keys.get(token)
            if protected_checkout and role is None:
                # The handler checks buyer credentials and only allows replays on this path.
                return await call_next(request)
        if not role:
            return JSONResponse(status_code=401, content={"error": {"code": "unauthorized", "message": "invalid_token"}})
        if (mode == "saas" or bound_only or required == "write") and role not in (required, "readwrite"):
            return JSONResponse(status_code=403, content={"error": {"code": "forbidden", "message": "insufficient_role"}})
        request.state.integration_authorized = True
        if binding:
            request.state.integration_tenant_id = binding.tenant_id
            operation = OPERATIONS.get((request.method, path.rstrip("/"))) if binding.integration_source == "1c" else None
            if operation:
                response = await call_next(request)
                await run_in_threadpool(record_exchange, binding.tenant_id, operation, response.status_code)
                return response
        return await call_next(request)
