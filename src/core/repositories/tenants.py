from __future__ import annotations

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from ..table_metadata import reflected_tables


class TenantsRepository:
    def __init__(self, session: Session) -> None:
        self.session = session
        self._table, = reflected_tables(session, "tenants")

    def list_all(self) -> list[dict]:
        rows = self.session.execute(select(self._table).order_by(self._table.c.created_at.desc())).mappings().all()
        return [dict(r) for r in rows]

    def is_enabled(self, tenant_id: str) -> bool:
        return bool(self.session.scalar(
            select(self._table.c.enabled).where(self._table.c.id == tenant_id)
        ))

    def create(self, tenant_id: str, name: str) -> None:
        stmt = pg_insert(self._table).values(id=tenant_id, name=name)
        stmt = stmt.on_conflict_do_nothing(index_elements=[self._table.c.id])
        self.session.execute(stmt)

    def set_enabled(self, tenant_id: str, enabled: bool) -> int:
        res = self.session.execute(update(self._table).where(self._table.c.id == tenant_id).values(enabled=enabled))
        return res.rowcount or 0




def maintenance_tenants() -> list[str | None]:
    from ..db import session_scope
    from ..mw.tenant import integration_access_mode

    if integration_access_mode() == "on-prem":
        return [None]
    with session_scope(tenant_id="") as session:
        return list(session.scalars(text("SELECT id FROM tenants WHERE enabled ORDER BY id")))
