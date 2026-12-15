from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from sqlalchemy import MetaData, Table, select, insert, update, delete
from sqlalchemy.orm import Session


class RefreshTokensRepository:
    def __init__(self, session: Session) -> None:
        self.session = session
        md = MetaData()
        self._refresh_tokens = Table("refresh_tokens", md, autoload_with=session.bind)

    def _hash_token(self, token: str) -> str:
        """Хэширует refresh токен"""
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create(
        self, user_id: int, token: str, family_id: str, expires_at: datetime
    ) -> int:
        """Создает новый refresh токен"""
        token_hash = self._hash_token(token)
        res = self.session.execute(
            insert(self._refresh_tokens).values(
                user_id=user_id,
                token_hash=token_hash,
                family_id=family_id,
                expires_at=expires_at,
            )
        )
        return int(res.inserted_primary_key[0])

    def get_valid(self, token: str, *, lock: bool = False) -> dict | None:
        """Получает валидный refresh токен"""
        token_hash = self._hash_token(token)
        now = datetime.now(timezone.utc)

        query = select(self._refresh_tokens).where(
            self._refresh_tokens.c.token_hash == token_hash,
            self._refresh_tokens.c.expires_at > now,
            self._refresh_tokens.c.revoked_at.is_(None),
        )
        if lock:
            query = query.with_for_update()
        row = self.session.execute(query).mappings().first()

        return dict(row) if row else None

    def revoke_token(self, token: str) -> bool:
        """Отзывает конкретный refresh токен"""
        token_hash = self._hash_token(token)
        now = datetime.now(timezone.utc)

        result = self.session.execute(
            update(self._refresh_tokens)
            .where(self._refresh_tokens.c.token_hash == token_hash)
            .values(revoked_at=now)
        )
        return result.rowcount > 0

    def revoke_family(self, family_id: str) -> int:
        """Отзывает все токены из семейства"""
        now = datetime.now(timezone.utc)

        result = self.session.execute(
            update(self._refresh_tokens)
            .where(self._refresh_tokens.c.family_id == family_id)
            .values(revoked_at=now)
        )
        return result.rowcount

    def revoke_user_tokens(self, user_id: int) -> int:
        """Отзывает все токены пользователя"""
        now = datetime.now(timezone.utc)

        result = self.session.execute(
            update(self._refresh_tokens)
            .where(self._refresh_tokens.c.user_id == user_id, self._refresh_tokens.c.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        return result.rowcount

    def cleanup_expired(self) -> int:
        """Удаляет истекшие токены"""
        now = datetime.now(timezone.utc)
        result = self.session.execute(
            delete(self._refresh_tokens).where(self._refresh_tokens.c.expires_at <= now)
        )
        return result.rowcount

    def get_user_active_tokens(self, user_id: int) -> list[dict]:
        """Получает все активные токены пользователя"""
        now = datetime.now(timezone.utc)

        rows = (
            self.session.execute(
                select(self._refresh_tokens).where(
                    self._refresh_tokens.c.user_id == user_id,
                    self._refresh_tokens.c.expires_at > now,
                    self._refresh_tokens.c.revoked_at.is_(None),
                )
            )
            .mappings()
            .all()
        )

        return [dict(row) for row in rows]
