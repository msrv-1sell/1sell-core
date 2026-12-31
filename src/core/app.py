from __future__ import annotations

from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.routing import APIRoute
import asyncio
import os
import traceback

from .api.oauth_demo import demo_oauth_enabled
from .logging import TraceLoggingMiddleware, setup_json_logging
from .versions import CORE_API_VERSION

# Строгий режим импортов для CI/тестов
STRICT_IMPORTS = os.getenv("STRICT_IMPORTS", "1") == "1"

def _handle_import_error(ctx: str, e: Exception) -> None:
    """Обработка ошибок импорта с возможностью строгого режима"""
    print(f"❌ [{ctx}] import/setup failed: {e}")
    traceback.print_exc()
    if STRICT_IMPORTS:
        raise

def _dump_routes(app: FastAPI) -> None:
    """Печать всех маршрутов для диагностики"""
    print("\n=== ROUTES ===")
    for r in app.routes:
        if isinstance(r, APIRoute):
            print(f"{','.join(sorted(r.methods))} {r.path}")
    print("=== END ROUTES ===\n")


def create_app() -> FastAPI:
    from starlette.routing import Route

    from .api.seller_mcp import build_mcp
    from .api.storefront_mcp import build_storefront_mcp
    from .mw.tenant import STOREFRONT_MCP_PATH

    mcp_transport, mcp_endpoint = build_mcp()
    storefront_transport, storefront_endpoint = build_storefront_mcp()
    try:
        from .services.ttl_cleanup import start_cleanup_scheduler
    except Exception as e:
        _handle_import_error("ttl_cleanup", e)
        start_cleanup_scheduler = None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if os.getenv("ENV") == "production":
            from .db import verify_runtime_role

            verify_runtime_role()

        async with (
            mcp_transport.router.lifespan_context(mcp_transport),
            storefront_transport.router.lifespan_context(storefront_transport),
        ):
            if start_cleanup_scheduler is None:
                yield
                return
            stop_event, task = start_cleanup_scheduler(asyncio.get_running_loop())
            app.state.ttl_cleanup_stop = stop_event
            try:
                yield
            finally:
                stop_event.set()
                await task

    app = FastAPI(
        title="1sell Platform Core API / Ядро 1sell",
        description=(
            "English: Core API for orders, products and integrations."
            " Optional headers: X-Request-Id, X-Trace-Id."
            "\n\n"
            "Русский: Ядро API для заказов, товаров и интеграций."
            " Необязательные заголовки: X-Request-Id, X-Trace-Id."
        ),
        version=CORE_API_VERSION,
        lifespan=lifespan,
    )

    # Подключаем middleware
    try:
        from .mw.user_id import UserIdMiddleware  # type: ignore
        app.add_middleware(UserIdMiddleware)
        from .mw.tenant import TenantMiddleware  # type: ignore
        from .mw.ratelimit import RateLimitMiddleware  # type: ignore
        app.add_middleware(RateLimitMiddleware)
        app.add_middleware(TenantMiddleware)
        from .mw.auth import AuthMiddleware  # type: ignore
        app.add_middleware(AuthMiddleware)
        from .mw.security import SecurityHeadersMiddleware  # type: ignore
        app.add_middleware(SecurityHeadersMiddleware)
        from .mw.guest_cookie import GuestCookieMiddleware  # type: ignore
        app.add_middleware(GuestCookieMiddleware)
    except Exception as e:
        _handle_import_error("middleware", e)

    # Основные роутеры
    try:
        from .api.health import router as health_router  # type: ignore
        app.include_router(health_router)
        # Глобальные обработчики ошибок
        from .api.errors import register_error_handlers  # type: ignore
        register_error_handlers(app)
    except Exception as e:
        _handle_import_error("health/errors", e)

    # Публичные каталоги/продукты
    try:
        from .api.catalog import router as catalog_router  # type: ignore
        app.include_router(catalog_router, prefix="/api/v1")
        from .api.products_list import router as products_router  # type: ignore
        app.include_router(products_router, prefix="/api/v1")
        from .api.facets import router as facets_router  # type: ignore
        app.include_router(facets_router, prefix="/api/v1")
        from .api.categories import router as categories_router  # type: ignore
        app.include_router(categories_router, prefix="/api/v1")
    except Exception as e:
        _handle_import_error("catalog/products/facets/categories", e)

    # Батч‑эндпоинты
    try:
        from .api.products_batch import router as products_batch_router  # type: ignore
        app.include_router(products_batch_router, prefix="/api/v1")
        from .api.offers_batch import router as offers_router  # type: ignore
        app.include_router(offers_router, prefix="/api/v1")
        from .api.prices_batch import router as prices_router  # type: ignore
        app.include_router(prices_router, prefix="/api/v1")
        from .api.stocks_batch import router as stocks_router  # type: ignore
        app.include_router(stocks_router, prefix="/api/v1")
        from .api.cart import router as cart_router  # type: ignore
        app.include_router(cart_router, prefix="/api/v1")
    except Exception as e:
        _handle_import_error("batch/cart", e)

    try:
        from .api.agent_checkout import router as agent_checkout_router
        app.include_router(agent_checkout_router, prefix="/api/v1")
    except Exception as e:
        _handle_import_error("agent_checkout", e)

    from .api.checkout_providers import router as checkout_providers_router
    app.include_router(checkout_providers_router, prefix="/api/v1")
    from .api import checkout_adapters

    app.include_router(checkout_adapters.seller)
    app.include_router(checkout_adapters.storefront)
    from .api.checkout_payment_notifications import router as payment_notifications_router
    app.include_router(payment_notifications_router)

    # Заказы/экспорт
    try:
        from .api.orders_list import router as orders_router  # type: ignore
        app.include_router(orders_router, prefix="/api/v1")
        from .api.orders_create import router as orders_create_router, storefront_internal as storefront_checkout_router
        app.include_router(orders_create_router, prefix="/api/v1")
        app.include_router(storefront_checkout_router)
        from .api.on_prem_checkout import router as on_prem_checkout_router
        app.include_router(on_prem_checkout_router)
        from .api.orders_statuses_batch import router as orders_statuses_router  # type: ignore
        app.include_router(orders_statuses_router, prefix="/api/v1")
        from .api.orders_export import router as orders_export_router  # type: ignore
        app.include_router(orders_export_router, prefix="/api/v1")
        from .api.integration_orders import router as integration_orders_router
        app.include_router(integration_orders_router, prefix="/api/v1")
        from .api.buyer_orders import router as buyer_orders_router
        app.include_router(buyer_orders_router, prefix="/api/v1")
        from .api.storefront_order_payment import router as storefront_order_payment_router
        app.include_router(storefront_order_payment_router, prefix="/api/v1")
        # orders_db удалён
    except Exception as e:
        _handle_import_error("orders/export", e)

    from .api.seller_memberships import router as seller_router
    from .api.seller_onboarding import router as seller_onboarding_router
    from .api.seller_operations import router as seller_operations_router
    app.include_router(seller_router)
    from .api.saas_extension_enrollment import peer_router as extension_peer_router, router as seller_extension_enrollment_router

    app.include_router(seller_extension_enrollment_router)
    app.include_router(extension_peer_router)
    app.include_router(seller_onboarding_router)
    app.include_router(seller_operations_router)
    from .api.seller_shipments import shipment_router
    from .services.cdek_profiles import shipment_service

    app.include_router(shipment_router(shipment_service()))
    from .api.seller_checkout_providers import router as seller_checkout_providers_router
    app.include_router(seller_checkout_providers_router)
    from .api.seller_fiscal_refunds import router as seller_fiscal_refunds_router
    app.include_router(seller_fiscal_refunds_router)
    from .api.seller_agent import router as seller_agent_router
    app.include_router(seller_agent_router)
    from .api.seller_catalog_ai import router as seller_catalog_ai_router
    app.include_router(seller_catalog_ai_router)
    from .api.seller_appearance import public_router as public_appearance_router, router as seller_appearance_router
    app.include_router(seller_appearance_router)
    app.include_router(public_appearance_router, prefix="/api/v1")
    from .api.studio_design import router as studio_design_router
    from .api.studio_release_callback import router as studio_release_callback_router
    app.include_router(studio_design_router)
    app.include_router(studio_release_callback_router)
    app.router.routes.append(Route("/mcp", mcp_endpoint))
    app.router.routes.append(Route(STOREFRONT_MCP_PATH, storefront_endpoint))

    from .api.billing import router as billing_router
    app.include_router(billing_router)
    from .api.ai_budget import router as ai_budget_router
    app.include_router(ai_budget_router)
    from .api.storefront_assistant import router as assistant_router
    app.include_router(assistant_router, prefix="/api/v1")
    from .api.connector_jobs import router as connector_jobs_router, worker_router as hosted_worker_router
    app.include_router(connector_jobs_router)
    app.include_router(hosted_worker_router)

    # Внутренние API
    try:
        from .api.internal_api_keys import router as internal_keys_router  # type: ignore
        app.include_router(internal_keys_router)
        from .api.metrics_push import router as metrics_push_router  # type: ignore
        app.include_router(metrics_push_router)
        from .api.webhooks import router as webhooks_router  # type: ignore
        app.include_router(webhooks_router)
        from .api.payments_public import router as payments_public_router  # type: ignore
        app.include_router(payments_public_router, prefix="/api/v1")
        from .api.payments import router as payments_router  # type: ignore
        app.include_router(payments_router, prefix="/api/v1")
        from .api.guest_orders import router as guest_orders_router  # type: ignore
        app.include_router(guest_orders_router, prefix="/api/v1")
        if os.getenv("ENV") == "dev":
            from .api.dev_tools import router as dev_router  # type: ignore
            app.include_router(dev_router)
    except Exception as e:
        _handle_import_error("payments", e)

    # Админка
    try:
        from .admin import router as admin_router  # type: ignore
        app.include_router(admin_router)
        from .api.media import router as media_router  # type: ignore
        app.include_router(media_router)
        from .api.media_static import router as media_static_router  # type: ignore
        app.include_router(media_static_router)
        from .api.media_attach import router as media_attach_router  # type: ignore
        app.include_router(media_attach_router)
        from .api.product_types import router as product_types_router  # type: ignore
        app.include_router(product_types_router, prefix="/api/v1")
    except Exception as e:
        _handle_import_error("admin/media", e)

    # Публичные эндпоинты аутентификации
    try:
        from .api.auth import router as auth_router, seller_auth_router, storefront_auth_router  # type: ignore
        app.include_router(auth_router, prefix="/api/v1")
        app.include_router(seller_auth_router)
        app.include_router(storefront_auth_router)
        from .api.meta import router as meta_router  # type: ignore
        app.include_router(meta_router, prefix="/api/v1")
        if demo_oauth_enabled():
            from .api.oauth_google import router as oauth_google_router
            from .api.oauth_vk import router as oauth_vk_router
            from .api.oauth_unified import router as oauth_unified_router

            app.include_router(oauth_google_router, prefix="/api/v1")
            app.include_router(oauth_vk_router, prefix="/api/v1")
            app.include_router(oauth_unified_router, prefix="/api/v1")
        from .api.account_addresses import router as account_addresses_router  # type: ignore
        app.include_router(account_addresses_router, prefix="/api/v1")
        from .api.address import router as address_router  # type: ignore
        app.include_router(address_router, prefix="/api/v1")
    except Exception as e:
        _handle_import_error("auth/oauth", e)

    # Печать всех маршрутов для диагностики
    _dump_routes(app)

    json_logging = os.getenv("JSON_LOGGING") == "1"
    slow_request_ms = int(os.getenv("SLOW_REQUEST_MS") or "0")
    if json_logging or slow_request_ms > 0:
        setup_json_logging()
    app.add_middleware(
        TraceLoggingMiddleware,
        log_requests=json_logging,
        slow_request_ms=slow_request_ms,
    )

    return app


