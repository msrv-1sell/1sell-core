"""Streamable HTTP MCP for shop-scoped seller grants."""

import json
import os
from contextvars import ContextVar

from fastapi import HTTPException
from mcp import types
from mcp.server import Server
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import TypeAdapter, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from ..services import seller_agent as agent, storefront_appearance as appearance
from ..services import seller_sync_retry as sync_retry
from ..services.saas_legal import require_store_policy

TOOLS: dict[str, tuple[agent.Block, str]] = {
    "list_catalog": ("catalog", "Search product names, external IDs and SKUs with category and minimum price."),
    "list_orders": ("orders", "Read recent order IDs, status, channel, total and creation time."),
    "get_sync_status": (
        "sync", "Read 1C exchange signals, marketplace queue counts, errors and last reconciliation results. "
        "Pass exactly one of order_id or sku for marketplace order details. Details require the sync, orders and catalog blocks.",
    ),
    "get_storefront_appearance": ("appearance", "Read the shop's storefront draft and published appearance."),
    "preview_sync_retry": (
        "sync_retry", "Prepare a retry of the latest failed marketplace reconciliation. An owner confirms in the cabinet."
    ),
    "update_storefront_appearance_draft": (
        "appearance_draft", "Save proposed storefront settings as a draft. The owner reviews and publishes separately."
    ),
}
SCHEMA = agent.ToolQuery.model_json_schema()
SYNC_QUERY = TypeAdapter(agent.SyncQuery)
SYNC_SCHEMA = {"type": "object", **SYNC_QUERY.json_schema()}
DRAFT_SCHEMA = appearance.DraftChange.model_json_schema()
SYNC_RETRY_SCHEMA = sync_retry.RetryPreview.model_json_schema()


def build_mcp():
    identity: ContextVar[tuple[str, str]] = ContextVar("seller_mcp_identity")

    async def list_tools(_context, _params):
        tenant, token_hash = identity.get()
        allowed = set(await run_in_threadpool(agent.external_blocks, tenant, token_hash))
        schemas = {"appearance_draft": DRAFT_SCHEMA, "sync_retry": SYNC_RETRY_SCHEMA}
        if {"sync", "orders", "catalog"}.issubset(allowed):
            schemas["sync"] = SYNC_SCHEMA
        return types.ListToolsResult(tools=[
            types.Tool(name=name, description=description,
                       input_schema=schemas.get(block, SCHEMA),
                       annotations=types.ToolAnnotations(read_only_hint=block in agent.READ_BLOCKS,
                                                         destructive_hint=False, open_world_hint=False))
            for name, (block, description) in TOOLS.items() if block in allowed
        ])

    async def call_tool(_context, params):
        try:
            block, _ = TOOLS[params.name]
            tenant, token_hash = identity.get()
            if block == "appearance_draft":
                change = appearance.DraftChange.model_validate(params.arguments or {})
                result = await run_in_threadpool(agent.change_appearance_draft, tenant, change, token_hash=token_hash)
            elif block == "sync_retry":
                preview = sync_retry.RetryPreview.model_validate(params.arguments or {})
                result = await run_in_threadpool(sync_retry.preview, tenant, preview, token_hash=token_hash)
            else:
                arguments = params.arguments or {}
                query = SYNC_QUERY.validate_python(arguments) if block == "sync" else agent.ToolQuery.model_validate(arguments)
                result = await run_in_threadpool(agent.report, tenant, block, query, token_hash=token_hash)
        except (HTTPException, KeyError, ValidationError):
            return types.CallToolResult(is_error=True, content=[
                types.TextContent(type="text", text="Tool unavailable or arguments invalid.")
            ])
        payload = result.model_dump(mode="json")
        return types.CallToolResult(structured_content=payload, content=[
            types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))
        ])

    server = Server("1sell seller tools", version="1.0.0", on_list_tools=list_tools, on_call_tool=call_tool)
    hosts = os.getenv("SELLER_MCP_ALLOWED_HOSTS", "seller.1sell.ru,localhost:*,127.0.0.1:*,testserver").split(",")
    transport = server.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True, max_request_body_size=16384,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts,
                                                    allowed_origins=["https://seller.1sell.ru"]),
    )

    class AuthenticatedTransport:
        async def __call__(self, scope, receive, send):
            authorization = Request(scope).headers.getlist("authorization")
            try:
                if len(authorization) != 1 or not authorization[0].startswith("Bearer "):
                    raise ValueError("Missing bearer")
                tenant, token_hash, _ = await run_in_threadpool(agent.grant_scope, authorization[0][7:])
            except (HTTPException, ValueError):
                response = JSONResponse({"error": "invalid_mcp_grant"}, status_code=401,
                                        headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})
                return await response(scope, receive, send)
            try:
                require_store_policy(tenant)
            except HTTPException as exc:
                response = JSONResponse({"error": exc.detail}, status_code=exc.status_code,
                                        headers={"Cache-Control": "no-store"})
                return await response(scope, receive, send)
            token = identity.set((tenant, token_hash))

            async def no_store(message):
                if message["type"] == "http.response.start":
                    headers = [(key, value) for key, value in message.get("headers", []) if key != b"cache-control"]
                    message["headers"] = headers + [(b"cache-control", b"no-store")]
                await send(message)

            try:
                await transport(scope, receive, no_store)
            finally:
                identity.reset(token)

    return transport, AuthenticatedTransport()
