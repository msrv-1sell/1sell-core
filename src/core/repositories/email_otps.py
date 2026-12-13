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

    def _hash_code(self, code: str) -> str:
        """Хэширует OTP код с солью"""
        salt = secrets.token_hex(16)
        digest = hashlib.sha256((salt + ":" + code).encode("utf-8")).hexdigest()
        return f"{salt}:{digest}"

    def create(
        self, email: str, code: str, expires_at: datetime, attempts_left: int = 3
    ) -> int:
        """Создает новый OTP код для email"""
        # Сначала удаляем все существующие OTP для этого email
        self.session.execute(
            delete(self._email_otps).where(self._email_otps.c.email == email)
        )

        # Создаем новый OTP
        code_hash = self._hash_code(code)
        res = self.session.execute(
            insert(self._email_otps).values(
                email=email,
                code_hash=code_hash,
                expires_at=expires_at,
                attempts_left=attempts_left,
            )
        )
        return int(res.inserted_primary_key[0])

    def get_valid(self, email: str, code: str) -> dict | None:
        """Получает валидный OTP код для email"""
        now = datetime.now(timezone.utc)
        row = (
            self.session.execute(
                select(self._email_otps).where(
                    self._email_otps.c.email == email,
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
        if self._verify_code(code, otp_data["code_hash"]):
            return otp_data
        return None

    def _verify_code(self, code: str, stored_hash: str) -> bool:
        """Проверяет OTP код против сохраненного хэша"""
        salt, separator, expected = stored_hash.partition(":")
        if not separator:
            return False
        digest = hashlib.sha256((salt + ":" + code).encode("utf-8")).hexdigest()
        return compare_digest(digest, expected)

    def decrement_attempts(self, email: str) -> bool:
        """Уменьшает количество попыток для email"""
        result = self.session.execute(
            update(self._email_otps)
            .where(self._email_otps.c.email == email)
            .values(attempts_left=self._email_otps.c.attempts_left - 1)
        )
        return result.rowcount > 0

    def consume(self, email: str) -> None:
        """Удаляет использованный OTP код"""
        self.session.execute(
            delete(self._email_otps).where(self._email_otps.c.email == email)
        )

    def cleanup_expired(self) -> int:
        """Удаляет истекшие OTP коды"""
        now = datetime.now(timezone.utc)
        result = self.session.execute(
            delete(self._email_otps).where(self._email_otps.c.expires_at <= now)
        )
        return result.rowcount
