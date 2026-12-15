from __future__ import annotations

import os
import secrets
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException

from ..db import session_scope
from ..repositories.api_keys import ApiKeysRepository, connector_channel
from ..repositories.tenants import TenantsRepository
from ..mw.tenant import integration_access_mode
from ..services.saas_legal import require_store_policy


_SHOW_INTERNAL = os.getenv("DOCS_INTERNAL", "0") == "1"
router = APIRouter(prefix="/internal/api-keys", tags=["internal"], include_in_schema=_SHOW_INTERNAL)


def _require_internal(header: Optional[str] = Header(default=None, alias="X-Internal-Token")) -> None:
    expected = os.getenv("INTERNAL_API_KEYS_TOKEN", "").strip()
    supplied = (header or "").strip()
    if not expected or not secrets.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8")):
        raise HTTPException(status_code=401, detail="unauthorized")


@router.get(
    "",
    dependencies=[Depends(_require_internal)],
    summary="List API keys / Список API-ключей",
    responses={200: {"description": "OK"}, 401: {"description": "Unauthorized"}},
)
def list_keys():
    with session_scope() as s:
        repo = ApiKeysRepository(s)
        return repo.list_all()


@router.post(
    "",
    dependencies=[Depends(_require_internal)],
    summary="Create API key / Создать API-ключ",
    responses={200: {"description": "Created"}, 401: {"description": "Unauthorized"}},
)
def create_key(role: str, tenant_id: str | None = None, integration_source: Literal["1c"] | None = None):
    key = secrets.token_urlsafe(24)
    with session_scope() as s:
        scoped_connector = connector_channel(role) is not None
        if integration_source and (scoped_connector or integration_access_mode() != "saas"):
            raise HTTPException(status_code=422, detail="invalid_integration_source")
        if scoped_connector or integration_access_mode() == "saas":
            if not scoped_connector and role not in {"read", "write", "readwrite"}:
                raise HTTPException(status_code=422, detail="invalid_role")
            if not tenant_id or not TenantsRepository(s).is_enabled(tenant_id):
                raise HTTPException(status_code=422, detail="active_tenant_required")
            require_store_policy(tenant_id)
        repo = ApiKeysRepository(s)
        repo.create(key, role, tenant_id, integration_source)
        s.commit()
    return {"key": key, "role": role}


@router.patch(
    "/{key}/disable",
    dependencies=[Depends(_require_internal)],
    summary="Disable API key / Отключить API-ключ",
    responses={200: {"description": "OK"}, 401: {"description": "Unauthorized"}, 404: {"description": "Not found"}},
)
def disable_key(key: str):
    with session_scope() as s:
        repo = ApiKeysRepository(s)
        updated = repo.set_enabled(key, False)
        s.commit()
    if not updated:
        raise HTTPException(status_code=404, detail="not_found")
    return {"ok": True}


