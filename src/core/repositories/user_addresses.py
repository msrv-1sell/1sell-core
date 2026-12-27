from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy import MetaData, Table, select, update, delete, insert, func  # type: ignore[import]
from sqlalchemy.orm import Session  # type: ignore[import]


class UserAddressesRepository:
    MAX_ADDRESSES_PER_USER = 50

    def __init__(self, session: Session) -> None:
        self.session = session
        md = MetaData()
        self._table = Table("user_addresses", md, autoload_with=session.bind)

    def list_for_user(self, user_id: int, tenant_id: str) -> list[dict[str, Any]]:
        stmt = (
            select(self._table)
            .where(
                self._table.c.user_id == user_id,
                self._table.c.tenant_id == tenant_id,
            )
            .order_by(self._table.c.is_default.desc(), self._table.c.updated_at.desc())
        )
        rows = self.session.execute(stmt).mappings().all()
        return [dict(row) for row in rows]

    def count_for_user(self, user_id: int, tenant_id: str) -> int:
        stmt = (
            select(func.count())
            .select_from(self._table)
            .where(
                self._table.c.user_id == user_id,
                self._table.c.tenant_id == tenant_id,
            )
        )
        return int(self.session.execute(stmt).scalar_one())

    def get_for_user(
        self, address_id: int, user_id: int, tenant_id: str, *, locked: bool = False
    ) -> dict[str, Any] | None:
        stmt = (
            select(self._table)
            .where(
                self._table.c.id == address_id,
                self._table.c.user_id == user_id,
                self._table.c.tenant_id == tenant_id,
            )
        )
        if locked:
            stmt = stmt.with_for_update(key_share=True)
        row = self.session.execute(stmt).mappings().first()
        return dict(row) if row else None

    def create(self, values: dict[str, Any]) -> dict[str, Any]:
        values.setdefault("created_at", datetime.now(timezone.utc))
        values.setdefault("updated_at", datetime.now(timezone.utc))
        stmt = insert(self._table).values(values).returning(self._table)
        row = self.session.execute(stmt).mappings().first()
        return dict(row)  # type: ignore[return-value]

    def unset_default(self, user_id: int, tenant_id: str, exclude_ids: Iterable[int] | None = None) -> None:
        conditions = [
            self._table.c.user_id == user_id,
            self._table.c.tenant_id == tenant_id,
            self._table.c.is_default.is_(True),
        ]
        if exclude_ids:
            conditions.append(~self._table.c.id.in_(list(exclude_ids)))

        stmt = (
            update(self._table)
            .where(*conditions)
            .values(is_default=False, updated_at=datetime.now(timezone.utc))
        )
        self.session.execute(stmt)

    def update(self, address_id: int, user_id: int, tenant_id: str, values: dict[str, Any]) -> dict[str, Any] | None:
        values.setdefault("updated_at", datetime.now(timezone.utc))
        stmt = (
            update(self._table)
            .where(
                self._table.c.id == address_id,
                self._table.c.user_id == user_id,
                self._table.c.tenant_id == tenant_id,
            )
            .values(values)
            .returning(self._table)
        )
        row = self.session.execute(stmt).mappings().first()
        return dict(row) if row else None

    def delete(self, address_id: int, user_id: int, tenant_id: str) -> None:
        stmt = delete(self._table).where(
            self._table.c.id == address_id,
            self._table.c.user_id == user_id,
            self._table.c.tenant_id == tenant_id,
        )
        self.session.execute(stmt)

    def touch_last_used(self, address_id: int, user_id: int, tenant_id: str) -> None:
        now = datetime.now(timezone.utc)
        stmt = (
            update(self._table)
            .where(
                self._table.c.id == address_id,
                self._table.c.user_id == user_id,
                self._table.c.tenant_id == tenant_id,
            )
            .values(last_used_at=now, updated_at=now)
        )
        self.session.execute(stmt)


