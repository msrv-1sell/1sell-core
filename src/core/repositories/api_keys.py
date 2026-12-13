from __future__ import annotations

import re

from sqlalchemy import MetaData, Table, select, text, update
from sqlalchemy.orm import Session


CONNECTOR_CHANNEL = r"[a-z0-9][a-z0-9_-]{0,47}"


def connector_channel(role: str) -> str | None:
    match = re.fullmatch(f"connector:({CONNECTOR_CHANNEL})", role)
    return match[1] if match else None


class ApiKeysRepository:
    def __init__(self, session: Session) -> None:
        self.session = session
        self._table = Table("api_keys", MetaData(), autoload_with=session.bind)

    @staticmethod
    def active_binding(session: Session, key: str) -> tuple[str, str] | None:
        row = ApiKeysRepository.active_binding_details(session, key)
        return (row.tenant_id, row.role) if row else None

    @staticmethod
    def active_binding_details(session: Session, key: str):
        return session.execute(text("""
            SELECT k.tenant_id, k.role, k.integration_source
            FROM api_keys AS k
            JOIN tenants AS t ON t.id = k.tenant_id
            WHERE k.key = :key AND k.enabled AND t.enabled AND t.id <> ''
        """), {"key": key}).one_or_none()

    def list_all(self) -> list[dict]:
        rows = self.session.execute(select(self._table)).mappings().all()
        return [dict(r) for r in rows]

    def create(self, key: str, role: str, tenant_id: str | None = None, integration_source: str | None = None) -> None:
        self.session.execute(self._table.insert().values(key=key, role=role, tenant_id=tenant_id,
                                                         integration_source=integration_source))

    def set_enabled(self, key: str, enabled: bool) -> int:
        res = self.session.execute(update(self._table).where(self._table.c.key == key).values(enabled=enabled))
        return res.rowcount or 0


