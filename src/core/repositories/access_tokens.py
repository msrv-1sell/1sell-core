from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from sqlalchemy import select, insert, update, delete
from sqlalchemy.orm import Session

from ..table_metadata import reflected_tables


class AccessTokensRepository:
    def __init__(self, session: Session) -> None:
        self.session = session
        self._access_tokens, = reflected_tables(session, "access_tokens")

    def _hash_token(self, token: str) -> str:
        """Хэширует access токен"""
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create(
        self, user_id: int, token: str, expires_at: datetime
    ) -> int:
        """Создает новый access токен"""
        token_hash = self._hash_token(token)
        res = self.session.execute(
            insert(self._access_tokens).values(
                user_id=user_id,
                token_hash=token_hash,
                expires_at=expires_at,
            )
        )
        return int(res.inserted_primary_key[0])

    def valid_query(self, token: str):
        """Select current sessions so callers can add authorization checks in one statement."""
        return select(self._access_tokens).where(
            self._access_tokens.c.token_hash == self._hash_token(token),
            self._access_tokens.c.expires_at > datetime.now(timezone.utc),
            self._access_tokens.c.revoked_at.is_(None),
        )

    def get_valid(self, token: str) -> dict | None:
        """Получает валидный access токен"""
        row = self.session.execute(self.valid_query(token)).mappings().first()
        return dict(row) if row else None

    def revoke_token(self, token: str) -> bool:
        """Отзывает конкретный access токен"""
        token_hash = self._hash_token(token)
        now = datetime.now(timezone.utc)

        result = self.session.execute(
            update(self._access_tokens)
            .where(self._access_tokens.c.token_hash == token_hash)
            .values(revoked_at=now)
        )
        return result.rowcount > 0

    def revoke_user_tokens(self, user_id: int) -> int:
        """Отзывает все токены пользователя"""
        now = datetime.now(timezone.utc)

        result = self.session.execute(
            update(self._access_tokens)
            .where(self._access_tokens.c.user_id == user_id, self._access_tokens.c.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        return result.rowcount

    def cleanup_expired(self) -> int:
        """Удаляет истекшие токены"""
        now = datetime.now(timezone.utc)
        result = self.session.execute(
            delete(self._access_tokens).where(self._access_tokens.c.expires_at <= now)
        )
        return result.rowcount
