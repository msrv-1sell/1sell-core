from __future__ import annotations

import hmac
import json
import os
from hashlib import sha256
from typing import Dict
from fastapi import APIRouter, Header, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from sqlalchemy import MetaData, Table

from ..db import session_scope
from ..mw.tenant import get_tenant_id, integration_access_mode
from ..repositories.batch import BatchRepository
from ..services.saas_legal import require_store_policy


_SHOW_INTERNAL = os.getenv("DOCS_INTERNAL", "0") == "1"
router = APIRouter(prefix="/internal/webhooks", tags=["webhooks"], include_in_schema=_SHOW_INTERNAL)


def _verify(signature: str, body_bytes: bytes, secret: str) -> bool:
    mac = hmac.new(secret.encode("utf-8"), msg=body_bytes, digestmod=sha256).hexdigest()
    return hmac.compare_digest(mac.encode("ascii"), signature.encode("utf-8"))


def _load_channel_secrets() -> Dict[str, str]:
    # формат: WEBHOOK_SECRETS="orders.status_changed:sec1,prices.updated:sec2"
    raw = os.getenv("WEBHOOK_SECRETS", "")
    result: Dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" not in part:
            # игнорируем некорректные элементы
            continue
        channel, secret = part.split(":", 1)
        result[channel.strip()] = secret.strip()
    return result


def _resolve_secret(channel: str) -> str | None:
    channel_secret = _load_channel_secrets().get(channel)
    common_secret = os.getenv("WEBHOOK_SECRET", "")
    return channel_secret or (common_secret if common_secret.strip() else None)


def _record_event(tenant_id: str, channel: str, data, key: str | None, body_hash: str) -> dict:
    response = {"ok": True}
    with session_scope(tenant_id=tenant_id) as session:
        if key is not None:
            scope = sha256(channel.encode()).hexdigest()[:32]
            replays = BatchRepository(session, tenant_id, f"webhook:{scope}")
            replays.lock()
            previous = replays.get_replay(key)
            if previous is not None:
                if previous.body_hash != body_hash:
                    raise HTTPException(409, detail={"code": "webhook_idempotency_conflict"})
                return response

        require_store_policy(tenant_id)
        events = Table("incoming_events", MetaData(), autoload_with=session.connection())
        session.execute(events.insert().values(event_type=channel, payload=data, tenant_id=tenant_id))
        if key is not None:
            replays.save_replay(key, body_hash, b'{"ok":true}')
    return response


async def _handle_channel(request: Request, channel: str, x_signature: str) -> dict:
    tenant_id = get_tenant_id()
    if integration_access_mode() == "saas":
        tenant_secrets = json.loads(os.getenv("SAAS_WEBHOOK_SECRETS", "{}"))
        secret = tenant_secrets.get(tenant_id, {}).get(channel)
    else:
        secret = _resolve_secret(channel)
    if secret is None:
        raise HTTPException(status_code=401, detail="invalid_signature")
    body = await request.body()
    if not _verify(x_signature or "", body, secret):
        raise HTTPException(status_code=401, detail="invalid_signature")

    try:
        data = json.loads(body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="invalid_json")

    key = request.headers.get("Idempotency-Key")
    if key is not None and (not key.strip() or len(key) > 128):
        raise HTTPException(422, detail={"code": "invalid_idempotency_key"})
    return await run_in_threadpool(_record_event, tenant_id, channel, data, key, sha256(body).hexdigest())


@router.post(
    "/orders.status_changed",
    summary="Webhook: order status changed / Изменение статуса заказа",
    description=(
        "English: Verifies HMAC signature (X-Signature) and stores event.\n\n"
        "Русский: Проверяет HMAC-подпись (X-Signature) и сохраняет событие."
    ),
    responses={200: {"description": "OK"}, 401: {"description": "Invalid signature"}, 400: {"description": "Invalid JSON"}},
)
async def orders_status_changed(request: Request, x_signature: str = Header(alias="X-Signature")):
    return await _handle_channel(request, "orders.status_changed", x_signature)


@router.post(
    "/{channel}",
    summary="Generic webhook / Универсальный вебхук",
    description="English/Russian: same logic as specific channels; verifies signature and stores event.",
)
async def webhooks_channel(channel: str, request: Request, x_signature: str = Header(alias="X-Signature")):
    # Общий обработчик для любых каналов
    return await _handle_channel(request, channel, x_signature)


