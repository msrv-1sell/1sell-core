from __future__ import annotations

import json
import os
import re
from contextvars import ContextVar

from sqlalchemy import text
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response


tenant_var: ContextVar[str] = ContextVar("tenant_id", default="default")
STOREFRONT_MCP_PATH = "/mcp/storefront"
ON_PREM_CHECKOUT_PATH = "/internal/on-prem/checkout"
PUBLIC_CHECKOUT_PATHS = ("/api/v1/checkout/providers", "/api/v1/checkout/shipping/quote")
_SELLER_CHECKOUT_PROFILE_PATH = re.compile(r"/api/v1/seller/shops/[^/]+/checkout-providers/[^/]+(?:/(?:check|disable))?/?")


def is_sensitive_checkout_profile_path(path: str) -> bool:
    return (_SELLER_CHECKOUT_PROFILE_PATH.fullmatch(path) is not None
            or (path.startswith("/internal/v1/seller/shops/") and "/checkout-adapters" in path)
            or path.startswith("/internal/v1/storefront/checkout-adapters")
            or path.startswith("/internal/v1/checkout-adapters/payment-notifications/"))


def get_tenant_id() -> str:
    return tenant_var.get()


def integration_access_mode() -> str:
    mode = os.getenv("INTEGRATION_ACCESS_MODE", "on-prem")
    if mode not in {"on-prem", "saas"}:
        raise RuntimeError("INTEGRATION_ACCESS_MODE must be on-prem or saas")
    return mode


def on_prem_checkout_enabled() -> bool:
    return integration_access_mode() == "on-prem" and os.getenv("ON_PREM_CHECKOUT_ENABLED") == "1"


STOREFRONT_PREFIXES = (
    "/api/v1/catalog/", "/api/v1/auth/", "/api/v1/agent-checkout/", "/api/v1/assistant/",
    "/api/v1/cart", "/api/v1/meta/", "/api/v1/utils/address/",
    "/media/", "/internal/webhooks/", "/api/v1/account/addresses",
)


def is_storefront_checkout(request: Request) -> bool:
    return request.method == "POST" and request.url.path.rstrip("/") == "/api/v1/orders"


def is_storefront_payment(request: Request) -> bool:
    prefix = "/api/v1/orders/"
    path = request.url.path.removesuffix("/")
    order_id, separator, operation = path.removeprefix(prefix).partition("/")
    return (
        request.method in {"GET", "POST"} and path.startswith(prefix)
        and bool(order_id) and bool(separator) and operation == "checkout/payment"
    )


DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
RESERVED_STORES = frozenset({"admin", "api", "assets", "demo", "mail", "seller", "www"})
_STUDIO_LICENSE_HOSTNAME = re.compile(r"studio-lic-[0-9a-f]{32}\.1sell\.ru")


def _normalize_storefront_host(host: str) -> str | None:
    match = re.fullmatch(r"([a-z0-9.-]+)\.?(?::([0-9]{1,5}))?", host.lower())
    if not match or (match[2] and int(match[2]) > 65535):
        return None
    return match[1].removesuffix(".")


def is_studio_license_hostname(hostname: str) -> bool:
    return bool(_STUDIO_LICENSE_HOSTNAME.fullmatch(hostname))


def verified_domains() -> dict[str, str]:
    domains = json.loads(os.getenv("SAAS_VERIFIED_DOMAINS", "{}"))
    if integration_access_mode() != "saas" or not isinstance(domains, dict):
        return domains
    return {host: tenant for host, tenant in domains.items()
            if not is_studio_license_hostname(_normalize_storefront_host(host) or "")}


def self_service_domain() -> str | None:
    domain = os.getenv("SAAS_SELF_SERVICE_DOMAIN", "")
    if integration_access_mode() != "saas" or not domain or len(domain) > 189:
        return None
    labels = domain.split(".")
    return domain if len(labels) >= 2 and all(DNS_LABEL.fullmatch(part) for part in labels) else None


def is_self_service_hostname(hostname: str) -> bool:
    domain = self_service_domain()
    if domain and hostname.endswith("." + domain):
        slug = hostname.removesuffix("." + domain)
        # All generated addresses are immediate children of the configured zone.
        return bool(DNS_LABEL.fullmatch(slug) and slug not in RESERVED_STORES
                    and not is_studio_license_hostname(hostname))
    return False


def resolve_storefront_host(host: str) -> str | None:
    hostname = _normalize_storefront_host(host)
    if hostname is None or (integration_access_mode() == "saas" and is_studio_license_hostname(hostname)):
        return None
    tenant_id = verified_domains().get(hostname)
    from ..db import session_scope
    from ..repositories.tenants import TenantsRepository

    if isinstance(tenant_id, str) and tenant_id:
        with session_scope(tenant_id="") as session:
            return tenant_id if TenantsRepository(session).is_enabled(tenant_id) else None
    if is_self_service_hostname(hostname):
        with session_scope(tenant_id="") as session:
            return session.scalar(text("SELECT id FROM tenants WHERE storefront_hostname = :host AND enabled"),
                                  {"host": hostname})
    return None


def managed_storefront_hostname(session, tenant_id: str) -> str | None:
    if not self_service_domain():
        return None
    hostname = session.scalar(text("SELECT storefront_hostname FROM tenants WHERE id = :id AND enabled"),
                              {"id": tenant_id})
    return hostname if hostname and is_self_service_hostname(hostname) else None


def storefront_tenant(request: Request) -> str | None:
    # The ingress validates Host against its TLS virtual host.
    hosts = request.headers.getlist("host")
    if len(hosts) == 1:
        return resolve_storefront_host(hosts[0])
    return None


def legal_storefront_refusal(request: Request, tenant_id: str) -> JSONResponse | None:
    from ..services import saas_legal

    if saas_legal.mode() == "pilot":
        return None
    path = request.url.path.rstrip("/")
    if path.startswith("/api/v1/guest-orders/"):
        code = "guest_order_link_unavailable"
    elif path.startswith(("/api/v1/auth/google/", "/api/v1/auth/vk/", "/api/v1/auth/oauth/", "/api/v1/utils/address/")):
        code = "store_legal_unavailable"
    elif (path.startswith(("/api/v1/catalog/", "/media/")) or path == "/api/v1/meta/appearance"
            or ((path == "/api/v1/cart" or path.startswith("/api/v1/cart/")) and request.method != "DELETE")
            or (path.startswith("/api/v1/account/addresses") and request.method in {"POST", "PATCH"})):
        code = saas_legal.store_access_error(tenant_id)
    elif request.method in {"POST", "PUT", "PATCH"} and path in {
        "/api/v1/products:batch", "/api/v1/offers:batch", "/api/v1/prices:batch", "/api/v1/stocks:batch",
        "/admin/media/upload-url", "/admin/media/attach",
    }:
        code = saas_legal.store_access_error(tenant_id)
    else:
        return None
    if code is None:
        return None
    return JSONResponse(status_code=403, headers={"Cache-Control": "no-store"},
                        content={"error": {"code": code, "message": code}})


class TenantMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        tenant_id = getattr(request.state, "integration_tenant_id", None)
        path = request.url.path
        if integration_access_mode() == "on-prem":
            if path.startswith("/internal/on-prem/"):
                tenant_id = "default"
            elif path == STOREFRONT_MCP_PATH:
                tenant_id = os.getenv("STOREFRONT_MCP_TENANT", "default")
            else:
                tenant_id = tenant_id or request.headers.get("X-Tenant-Id") or "default"
        elif tenant_id is None:
            from .auth import is_buyer_order_request

            if (
                path == STOREFRONT_MCP_PATH or path.startswith(STOREFRONT_PREFIXES) or is_buyer_order_request(request)
                or is_storefront_checkout(request) or is_storefront_payment(request)
                or path.rstrip("/") in PUBLIC_CHECKOUT_PATHS
            ):
                tenant_id = await run_in_threadpool(storefront_tenant, request)
                if tenant_id is None:
                    return JSONResponse(
                        status_code=404,
                        headers={"Cache-Control": "no-store"},
                        content={"error": {"code": "storefront_not_found", "message": "Unknown storefront"}},
                    )
            else:
                tenant_id = ""
        refusal = legal_storefront_refusal(request, tenant_id)
        if refusal is not None:
            return refusal
        scope = tenant_var.set(tenant_id)
        try:
            response = await call_next(request)
            if tenant_id:
                response.headers.setdefault("X-Tenant-Id", tenant_id)
            return response
        finally:
            tenant_var.reset(scope)
