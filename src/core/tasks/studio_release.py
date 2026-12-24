"""Refresh the configured self-hosted Studio release."""

import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

from fastapi import HTTPException
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from ..celery_app import REDIS_URL, celery_app
from ..services import studio_design, studio_release, studio_release_onprem

REFRESH_BATCH_SIZE = 16
REFRESH_WORKERS = 4
CURSOR_TTL = 86_400


def _refresh(tenant_id=None) -> str:
    try:
        return studio_release_onprem.refresh(tenant_id).status
    except (*studio_release._BAD_INPUT, HTTPException, SQLAlchemyError):
        return "unavailable"


def _next_batch(stores: tuple[str, ...]) -> tuple[str, ...]:
    if len(stores) <= REFRESH_BATCH_SIZE:
        return stores
    identity = studio_release.wire.canonical_json([os.getenv("STUDIO_RELEASE_INSTALLATION_ID"), stores])
    key = "studio:onprem:refresh:" + sha256(identity).hexdigest()
    with Redis.from_url(REDIS_URL, socket_connect_timeout=1, socket_timeout=1) as redis:
        with redis.pipeline() as transaction:
            position, _ = transaction.incr(key).expire(key, CURSOR_TTL).execute()
    batches = (len(stores) + REFRESH_BATCH_SIZE - 1) // REFRESH_BATCH_SIZE
    offset = (position - 1) % batches * REFRESH_BATCH_SIZE
    return stores[offset:offset + REFRESH_BATCH_SIZE]


@celery_app.task(ignore_result=True)
def refresh_onprem_release() -> str | dict[str, int]:
    if not studio_design.enabled() or not studio_release_onprem.enabled():
        return "disabled"
    if not studio_release_onprem.registered_mode():
        return _refresh()
    try:
        batch = _next_batch(studio_release_onprem.registered_stores())
    except (ValueError, RedisError):
        return "unavailable"
    if len(batch) <= REFRESH_WORKERS:
        return dict(Counter(map(_refresh, batch)))
    with ThreadPoolExecutor(max_workers=REFRESH_WORKERS) as pool:
        return dict(Counter(pool.map(_refresh, batch)))
