from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Query, Response
from sqlalchemy import MetaData, Table, select

from ..catalog_attributes import ATTRIBUTE_STORAGE_COLUMNS
from ..db import session_scope
from ..mw.tenant import get_tenant_id


router = APIRouter(tags=["products"])  # публичный каталог


def _parse_dt(value: str) -> datetime:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@router.get(
    "/products",
    summary="List products delta / Список продуктов по дельте",
    description=(
        "English: Returns products updated after 'updated_since' watermark, with next watermark in X-Next-Updated-Since.\n\n"
        "Русский: Возвращает продукты, обновлённые после 'updated_since', и водяной знак X-Next-Updated-Since."
    ),
    responses={
        200: {"description": "OK"},
        422: {"description": "Validation error"},
    },
)
def list_products_delta(
    response: Response,
    updated_since: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
):
    md = MetaData()
    with session_scope() as s:
        t = Table("products", md, autoload_with=s.bind)
        stmt = select(*(column for column in t.c if column.name != "tenant_id" and column.name not in ATTRIBUTE_STORAGE_COLUMNS))
        stmt = stmt.where(t.c.tenant_id == get_tenant_id())
        if updated_since:
            stmt = stmt.where(t.c.updated_at > _parse_dt(updated_since))
        stmt = stmt.order_by(t.c.updated_at.asc()).limit(limit)
        rows = s.execute(stmt).mappings().all()
    response.headers.append("Vary", "X-Tenant-Id")
    if rows:
        response.headers["X-Next-Updated-Since"] = rows[-1]["updated_at"].isoformat().replace("+00:00", "Z")
    return [dict(r) for r in rows]


