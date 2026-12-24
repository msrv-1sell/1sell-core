"""Model Context Protocol tools for one public storefront and its buyer grants."""

import json
import os
import re
from contextvars import ContextVar
from decimal import Decimal
from typing import Annotated
from urllib.parse import quote

from fastapi import HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials
from mcp import types
from mcp.server import Server
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from ..db import session_scope
from ..mw.tenant import STOREFRONT_MCP_PATH, get_tenant_id, integration_access_mode
from ..services.saas_legal import require_store_policy
from ..repositories.agent_checkout import AgentCheckoutRepository
from . import agent_checkout as checkout, catalog


class SearchProducts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)] = ""
    price_min: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    price_max: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    limit: int = Field(default=10, ge=1, le=20)
    offset: int = Field(default=0, ge=0, le=100_000)


class ReadProduct(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: str = Field(min_length=1, max_length=128)
    offer_limit: int = Field(default=20, ge=1, le=50)
    offer_offset: int = Field(default=0, ge=0, le=100_000)


class ReadQuote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quote_id: str = Field(pattern=r"^[a-f0-9]{32}$")


TOOLS: dict[str, tuple[type[BaseModel], str]] = {
    "search_products": (SearchProducts, "Search titles and regular prices in this storefront."),
    "get_product": (ReadProduct, "Read a product and a page of its variants with regular prices and availability."),
    "create_quote": (
        checkout.QuoteRequest,
        "Prepare a pickup quote using offer IDs or SKUs. Send its confirmation URL to the buyer.",
    ),
    "get_quote": (ReadQuote, "Read a quote and check whether the buyer has confirmed it on the storefront."),
    "purchase_quote": (ReadQuote, "Place the confirmed order and get the payment action. Repeats return the same order."),
    "get_purchase": (ReadQuote, "Read the existing order and current payment status for the quote."),
}
PUBLIC_TOOLS = {"search_products", "get_product"}
GRANT_AUTHORIZATION = re.compile(r"Bearer (agent_[A-Za-z0-9_-]{43})", re.IGNORECASE)
STOREFRONT_HOST = re.compile(r"([a-z0-9.-]+?)(?:\.)?(?::([0-9]{1,5}))?")


def describe_tool(name: str, definition: tuple[type[BaseModel], str]) -> types.Tool:
    schema, description = definition
    return types.Tool(
        name=name, description=description, input_schema=schema.model_json_schema(),
        annotations=types.ToolAnnotations(
            read_only_hint=name not in {"create_quote", "purchase_quote"},
            destructive_hint=name == "purchase_quote",
            idempotent_hint=name == "purchase_quote",
            open_world_hint=name == "purchase_quote",
        ),
    )


def nullable_amount(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def search_products(query: SearchProducts, origin: str) -> dict:
    if query.price_min is not None and query.price_max is not None and query.price_min > query.price_max:
        checkout.fail(422, "invalid_price_range", "Minimum price exceeds maximum price")
    products = catalog.list_catalog_products(
        q=query.query, category=None, filters=None, ids=None,
        price_min=nullable_amount(query.price_min), price_max=nullable_amount(query.price_max),
        sort="updated_desc", limit=query.limit + 1, offset=query.offset,
    )
    return {
        "products": [
            {
                **product.model_dump(mode="json", include={"id", "title", "category", "min_price", "primary_image_url"}),
                "product_url": f"{origin}/product/{quote(product.id, safe='')}",
            }
            for product in products[:query.limit]
        ],
        "next_offset": query.offset + query.limit if len(products) > query.limit else None,
    }


def read_product(query: ReadProduct, origin: str) -> dict:
    product = catalog.get_product_detail(query.product_id)
    offers = sorted(product.offers, key=lambda offer: offer.id)
    end = query.offer_offset + query.offer_limit
    return {
        **product.model_dump(mode="json", include={
            "id", "title", "category", "min_price", "primary_image_url", "specifications",
        }),
        "description": product.description_md[:2500] if product.description_md else None,
        "product_url": f"{origin}/product/{quote(product.id, safe='')}",
        "offers": [
            offer.model_dump(mode="json", include={
                "id", "sku", "price", "in_stock", "available_quantity", "specifications",
            })
            for offer in offers[query.offer_offset:end]
        ],
        "next_offer_offset": end if end < len(offers) else None,
    }


def use_grant(name: str, arguments: BaseModel, origin: str, credentials: HTTPAuthorizationCredentials) -> dict:
    response = Response()
    if name == "create_quote":
        result = checkout.create_quote(arguments, response, credentials)
    elif name == "get_quote":
        result = checkout.get_quote(arguments.quote_id, response, None, credentials)
    elif name == "purchase_quote":
        result = checkout.purchase_quote(arguments.quote_id, response, credentials, arguments.quote_id)
    else:
        purchase = checkout.get_purchase(arguments.quote_id, response, None, credentials)
        return purchase.model_dump(mode="json", include=set(checkout.PurchaseResponse.model_fields))
    data = result.model_dump(mode="json", exclude={"buyer_id"})
    if name in {"create_quote", "get_quote"}:
        data["confirmation_url"] = f"{origin}/agent-checkout/quotes/{result.id}"
    return data


def verify_grant(credentials: HTTPAuthorizationCredentials) -> None:
    with session_scope() as session:
        checkout.require_grant(AgentCheckoutRepository(session, get_tenant_id()), credentials)


def tool_result(data: dict, *, error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(
        is_error=error, structured_content=data,
        content=[types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
    )


def build_storefront_mcp():
    context: ContextVar[tuple[str, HTTPAuthorizationCredentials | None]] = ContextVar("storefront_mcp_identity")

    async def list_tools(_context, _params):
        _, credentials = context.get()
        return types.ListToolsResult(tools=[
            describe_tool(name, definition) for name, definition in TOOLS.items()
            if credentials is not None or name in PUBLIC_TOOLS
        ])

    async def call_tool(_context, params):
        name = params.name
        origin, credentials = context.get()
        if name not in TOOLS:
            return tool_result({"error": "unknown_tool"}, error=True)
        if credentials is None and name not in PUBLIC_TOOLS:
            return tool_result({"error": "buyer_grant_required"}, error=True)
        try:
            arguments = TOOLS[name][0].model_validate(params.arguments or {})
            if name in PUBLIC_TOOLS:
                require_store_policy(get_tenant_id())
            if name == "search_products":
                data = await run_in_threadpool(search_products, arguments, origin)
            elif name == "get_product":
                data = await run_in_threadpool(read_product, arguments, origin)
            else:
                data = await run_in_threadpool(use_grant, name, arguments, origin, credentials)
        except ValidationError:
            return tool_result({"error": "invalid_arguments"}, error=True)
        except HTTPException as exc:
            code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
            return tool_result({"error": code or "request_failed", "status": exc.status_code}, error=True)
        return tool_result(data)

    server = Server("1sell storefront", version="1.0.0", on_list_tools=list_tools, on_call_tool=call_tool)
    transport = server.streamable_http_app(
        streamable_http_path=STOREFRONT_MCP_PATH, stateless_http=True, json_response=True,
        max_request_body_size=16384,
        # Host resolution happens in TenantMiddleware. The endpoint checks Origin against that host.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    class StorefrontTransport:
        async def __call__(self, scope, receive, send):
            headers = Request(scope).headers
            hosts = headers.getlist("host")
            host = hosts[0].lower() if len(hosts) == 1 else ""
            match = STOREFRONT_HOST.fullmatch(host)
            saas = integration_access_mode() == "saas"
            allowed = os.getenv("STOREFRONT_MCP_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver").split(",")
            if not match or (match[2] and int(match[2]) > 65535) or (not saas and match[1] not in allowed):
                return await reject(scope, receive, send, 421, "storefront_host_required")
            origin = f"https://{host}" if saas else os.getenv("STOREFRONT_MCP_PUBLIC_ORIGIN", "").rstrip("/")
            allowed_origins = {f"https://{host}"} if saas else {f"http://{host}", f"https://{host}"}
            supplied = headers.getlist("origin")
            if supplied and (len(supplied) != 1 or supplied[0] not in allowed_origins):
                return await reject(scope, receive, send, 403, "invalid_origin")
            authorization = headers.getlist("authorization")
            credentials = None
            if authorization:
                bearer = GRANT_AUTHORIZATION.fullmatch(authorization[0]) if len(authorization) == 1 else None
                if bearer is None:
                    return await reject(scope, receive, send, 401, "invalid_buyer_grant")
                credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=bearer[1])
                try:
                    await run_in_threadpool(verify_grant, credentials)
                except HTTPException:
                    return await reject(scope, receive, send, 401, "invalid_buyer_grant")
            marker = context.set((origin, credentials))

            async def no_store(message):
                if message["type"] == "http.response.start":
                    response_headers = [(key, value) for key, value in message.get("headers", []) if key != b"cache-control"]
                    message["headers"] = response_headers + [(b"cache-control", b"no-store")]
                await send(message)

            try:
                await transport(scope, receive, no_store)
            finally:
                context.reset(marker)

    return transport, StorefrontTransport()


async def reject(scope, receive, send, status: int, code: str):
    headers = {"Cache-Control": "no-store"}
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    await JSONResponse({"error": code}, status_code=status, headers=headers)(scope, receive, send)
