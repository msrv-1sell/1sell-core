from __future__ import annotations

import hashlib
from hmac import compare_digest
import secrets
from datetime import datetime, timezone

from sqlalchemy import MetaData, Table, select, insert, update, delete
from sqlalchemy.orm import Session


class EmailOtpsRepository:
    def __init__(self, session: Session) -> None:
        self.session = session
        md = MetaData()
        self._email_otps = Table("email_otps", md, autoload_with=session.bind)

    @staticmethod
    def _digest(salt: str, code: str, purpose: str | None) -> str:
        value = f"{salt}:{code}" if purpose is None else f"{salt}:{purpose}:{code}"
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _prefix(purpose: str) -> str:
        return f"v1${hashlib.sha256(purpose.encode()).hexdigest()}$"

    def _scope(self, email: str, purpose: str | None):
        stored = self._email_otps.c.code_hash
        matches = stored.startswith(self._prefix(purpose)) if purpose is not None else ~stored.startswith("v1$")
        return (self._email_otps.c.email == email) & matches

    def issued_since(self, email: str, since: datetime, *, purpose: str | None = None) -> bool:
        return bool(self.session.scalar(select(self._email_otps.c.id).where(
            self._scope(email, purpose), self._email_otps.c.created_at >= since,
        ).limit(1)))

    def create(
        self, email: str, code: str, expires_at: datetime, attempts_left: int = 3, *, purpose: str | None = None
    ) -> int:
        """Создает новый OTP код для email"""
        self.session.execute(delete(self._email_otps).where(self._scope(email, purpose)))

        # Создаем новый OTP
        salt = secrets.token_hex(16)
        code_hash = f"{salt}:{self._digest(salt, code, purpose)}"
        if purpose is not None:
            code_hash = self._prefix(purpose) + code_hash
        res = self.session.execute(
            insert(self._email_otps).values(
                email=email,
                code_hash=code_hash,
                expires_at=expires_at,
                attempts_left=attempts_left,
            )
        )
        return int(res.inserted_primary_key[0])

    def get_valid(self, email: str, code: str, *, purpose: str | None = None) -> dict | None:
        """Получает валидный OTP код для email"""
        now = datetime.now(timezone.utc)
        row = (
            self.session.execute(
                select(self._email_otps).where(
                    self._scope(email, purpose),
                    self._email_otps.c.expires_at > now,
                    self._email_otps.c.attempts_left > 0,
                ).with_for_update()
            )
            .mappings()
            .first()
        )

        if not row:
            return None

        # Проверяем код
        otp_data = dict(row)
        if self._verify_code(code, otp_data["code_hash"], purpose):
            return otp_data
        return None

    def _verify_code(self, code: str, stored_hash: str, purpose: str | None) -> bool:
        """Проверяет OTP код против сохраненного хэша"""
        if purpose is not None:
            stored_hash = stored_hash.removeprefix(self._prefix(purpose))
        salt, separator, expected = stored_hash.partition(":")
        if not separator:
            return False
        return compare_digest(self._digest(salt, code, purpose), expected)

    def decrement_attempts(self, email: str, *, purpose: str | None = None) -> bool:
        """Уменьшает количество попыток для email"""
        result = self.session.execute(
            update(self._email_otps)
            .where(self._scope(email, purpose), self._email_otps.c.attempts_left > 0)
            .values(attempts_left=self._email_otps.c.attempts_left - 1)
        )
        return result.rowcount > 0

    def consume(self, email: str, *, purpose: str | None = None) -> None:
        """Удаляет использованный OTP код"""
        self.session.execute(
            delete(self._email_otps).where(self._scope(email, purpose))
        )

    def cleanup_expired(self) -> int:
        """Удаляет истекшие OTP коды"""
        now = datetime.now(timezone.utc)
        result = self.session.execute(
            delete(self._email_otps).where(self._email_otps.c.expires_at <= now)
        )
        return result.rowcount
