from __future__ import annotations

import asyncio
import logging
import os
from time import monotonic
from typing import Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..db import session_scope
from ..repositories.tenants import maintenance_tenants
from .agent_stock_cleanup import cleanup_agent_stock_once
from .catalog_ai_drafts import cleanup_catalog_ai_once
from .checkout_shipping import cleanup_shipping_quotes
from . import payment_reconciliation


logger = logging.getLogger(__name__)

TTL_DAYS = int(os.getenv("CART_TTL_DAYS", "30"))
STOCK_INTERVAL_SECONDS = 60
INTERVAL_SECONDS = int(os.getenv("CART_CLEANUP_INTERVAL_SECONDS", "3600"))


def cleanup_carts_once(session: Session, ttl_days: int) -> int:
    result = session.execute(
        text(
            "DELETE FROM carts "
            "WHERE tenant_id = current_setting('app.tenant_id', true) AND updated_at < CURRENT_TIMESTAMP - make_interval(days => CAST(:days AS integer))"
        ),
        {"days": ttl_days},
    )
    return result.rowcount or 0


async def _cleanup_loop(stop_event: asyncio.Event) -> None:
    next_cart_cleanup = 0.0
    next_stock_cleanup = monotonic() + STOCK_INTERVAL_SECONDS
    while not stop_event.is_set():
        if monotonic() >= next_cart_cleanup:
            try:
                for tenant_id in maintenance_tenants():
                    with session_scope(tenant_id=tenant_id) as s:
                        cleanup_carts_once(s, TTL_DAYS)
                    if tenant_id is not None:
                        try:
                            with session_scope(tenant_id=tenant_id) as s:
                                cleanup_shipping_quotes(s, tenant_id)
                        except Exception:
                            logger.warning("Shipping quote cleanup failed")
            except Exception:
                pass
            next_cart_cleanup = monotonic() + INTERVAL_SECONDS
        if monotonic() >= next_stock_cleanup:
            try:
                await asyncio.to_thread(cleanup_agent_stock_once)
            except Exception:
                pass
            next_stock_cleanup = monotonic() + STOCK_INTERVAL_SECONDS
        try:
            delay = max(0, min(next_cart_cleanup, next_stock_cleanup) - monotonic())
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            continue


async def _payment_reconciliation_loop(stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            await asyncio.to_thread(payment_reconciliation.reconcile_once)
        except Exception:
            logger.warning("Test payment reconciliation pass failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=payment_reconciliation.INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            continue


async def _run_schedulers(stop_event: asyncio.Event) -> None:
    async with asyncio.TaskGroup() as group:
        group.create_task(_cleanup_loop(stop_event))
        group.create_task(_catalog_ai_cleanup_loop(stop_event))
        if payment_reconciliation.enabled():
            group.create_task(_payment_reconciliation_loop(stop_event))


async def _catalog_ai_cleanup_loop(stop_event: asyncio.Event) -> None:
    delay = min(60, INTERVAL_SECONDS)
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            try:
                await asyncio.to_thread(cleanup_catalog_ai_once)
            except Exception:
                logger.warning("Catalog AI draft cleanup failed")
            delay = INTERVAL_SECONDS


def start_cleanup_scheduler(
    loop: Optional[asyncio.AbstractEventLoop] = None,
) -> tuple[asyncio.Event, asyncio.Task[None]]:
    """Запускает очистку TTL корзин и возвращает событие остановки и задачу."""
    loop = loop or asyncio.get_event_loop()
    stop_event: asyncio.Event = asyncio.Event()
    task = loop.create_task(_run_schedulers(stop_event))
    return stop_event, task


