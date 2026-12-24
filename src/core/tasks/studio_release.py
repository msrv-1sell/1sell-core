"""Refresh the configured self-hosted Studio release."""

import os
from collections import Counter
from hashlib import sha256
from time import monotonic

from fastapi import HTTPException
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from ..celery_app import REDIS_URL, celery_app
from ..services import studio_design, studio_release, studio_release_onprem

REFRESH_BATCH_SIZE = 16
LEGACY_BATCH_SIZE = 4
REFRESH_SECONDS = 16
CURSOR_TTL = 86_400


def _refresh(tenant_id=None) -> str:
    try:
        return studio_release_onprem.refresh(tenant_id).status
    except (*studio_release._BAD_INPUT, HTTPException, SQLAlchemyError):
        return "unavailable"


def _refresh_registered(stores: tuple[str, ...]) -> dict[str, int]:
    if len(stores) <= LEGACY_BATCH_SIZE:
        return dict(Counter(map(_refresh, stores)))
    installation = os.getenv("STUDIO_RELEASE_INSTALLATION_ID", "")
    namespace = "studio:onprem:refresh:" + sha256(installation.encode()).hexdigest()
    cursor = namespace + ":" + sha256(studio_release.wire.canonical_json(stores)).hexdigest()
    deadline = monotonic() + REFRESH_SECONDS
    results = Counter()
    with Redis.from_url(REDIS_URL, socket_connect_timeout=1, socket_timeout=1) as redis:
        # A purchase can authorize many shops. Serialize their observations even
        # when several worker processes pick up tasks for the same installation.
        with redis.lock(namespace + ":lock", timeout=30, blocking=False):
            for _ in range(min(len(stores), REFRESH_BATCH_SIZE)):
                with redis.pipeline() as transaction:
                    position, _ = transaction.incr(cursor).expire(cursor, CURSOR_TTL).execute()
                results[_refresh(stores[(position - 1) % len(stores)])] += 1
                if position % len(stores) == 0 or monotonic() >= deadline:
                    break
    return dict(results)


@celery_app.task(ignore_result=True)
def refresh_onprem_release() -> str | dict[str, int]:
    if not studio_design.enabled() or not studio_release_onprem.enabled():
        return "disabled"
    if not studio_release_onprem.registered_mode():
        return _refresh()
    try:
        return _refresh_registered(studio_release_onprem.registered_stores())
    except (ValueError, RedisError):
        return "unavailable"
