from __future__ import annotations

from datetime import datetime, timezone
from sqlalchemy import MetaData, Table, select, update, insert
from sqlalchemy.orm import Session


class UsersRepository:
    def __init__(self, session: Session) -> None:
        self.session = session
        md = MetaData()
        self._users = Table("users", md, autoload_with=session.bind)

    def get_by_email(self, email: str, *, lock: bool = False) -> dict | None:
        query = select(self._users).where(self._users.c.email == email)
        if lock:
            query = query.with_for_update()
        row = self.session.execute(query).mappings().first()
        return dict(row) if row else None

    def get_by_id(self, user_id: int) -> dict | None:
        row = self.session.execute(select(self._users).where(self._users.c.id == user_id)).mappings().first()
        return dict(row) if row else None

    def create(self, email: str, password_hash: str | None = None) -> int:
        """Создает нового пользователя (password_hash может быть None для OTP-only)"""
        res = self.session.execute(
            insert(self._users).values(
                email=email, 
                password_hash=password_hash,
                is_confirmed=False
            )
        )
        return int(res.inserted_primary_key[0])

    def confirm(self, user_id: int) -> None:
        """Подтверждает email пользователя"""
        now = datetime.now(timezone.utc)
        self.session.execute(
            update(self._users)
            .where(self._users.c.id == user_id, self._users.c.is_confirmed.is_(False))
            .values(
                is_confirmed=True,
                email_confirmed_at=now
            )
        )

    def update_password(self, user_id: int, password_hash: str) -> None:
        """Обновляет пароль пользователя"""
        self.session.execute(
            update(self._users)
            .where(self._users.c.id == user_id)
            .values(password_hash=password_hash)
        )

    def update_password_if_current(
        self, user_id: int, current_hash: str, password_hash: str
    ) -> bool:
        result = self.session.execute(
            update(self._users)
            .where(self._users.c.id == user_id, self._users.c.password_hash == current_hash)
            .values(password_hash=password_hash)
            .returning(self._users.c.id)
        )
        return result.scalar_one_or_none() is not None

    def is_otp_only(self, user_id: int) -> bool:
        """Проверяет, является ли пользователь OTP-only (без пароля)"""
        user = self.get_by_id(user_id)
        return user is not None and user.get("password_hash") is None


