from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import MetaData, Table, select, insert, delete, func
from sqlalchemy.orm import Session


class IdempotencyRepository:
    def __init__(self, session: Session) -> None:
        self.session = session
        self._tenant = func.current_setting("app.tenant_id", True)
        md = MetaData()
        self._idempotency_keys = Table(
            "idempotency_keys", md, autoload_with=session.connection()
        )

    def _hash_request(self, request_data: dict) -> str:
        """Хэширует данные запроса для проверки идентичности"""
        # Сортируем ключи для консистентности
        sorted_data = json.dumps(
            request_data, sort_keys=True, default=_json_default
        )
        return hashlib.sha256(sorted_data.encode("utf-8")).hexdigest()

    def create(
        self,
        key: str,
        endpoint: str,
        user_id: Optional[str],
        request_data: dict,
        response_data: dict,
        status_code: int,
        ttl_hours: int = 24,
    ) -> int:
        """Создает новую запись idempotency"""
        request_hash = self._hash_request(request_data)
        expires_at = datetime.now(timezone.utc) + timedelta(hours=ttl_hours)

        res = self.session.execute(
            insert(self._idempotency_keys).values(
                tenant_id=self._tenant,
                key=key,
                endpoint=endpoint,
                user_id=user_id,
                request_hash=request_hash,
                response_data=json.dumps(
                    _sanitize_json(response_data), default=_json_default
                ),
                status_code=status_code,
                expires_at=expires_at,
            )
        )
        return int(res.inserted_primary_key[0])

    def get_valid(
        self, key: str, endpoint: str, user_id: Optional[str], request_data: dict
    ) -> dict | None:
        """Получает валидную запись idempotency"""
        request_hash = self._hash_request(request_data)
        now = datetime.now(timezone.utc)

        row = (
            self.session.execute(
                self._key_query(key, endpoint, user_id).where(
                    self._idempotency_keys.c.request_hash == request_hash,
                    self._idempotency_keys.c.expires_at > now,
                )
            )
            .mappings()
            .first()
        )

        if row:
            result = dict(row)
            # Парсим JSON ответ
            if result["response_data"]:
                result["response_data"] = json.loads(result["response_data"])
            return result

        return None

    def find_for_key(self, key: str, endpoint: str, user_id: str | None):
        """Return at most two rows so callers can reject ambiguous legacy keys."""
        return self.session.execute(
            self._key_query(key, endpoint, user_id).limit(2)
        ).mappings().all()

    def _key_query(self, key: str, endpoint: str, user_id: str | None):
        table = self._idempotency_keys
        return select(table).where(
            table.c.tenant_id == self._tenant, table.c.key == key,
            table.c.endpoint == endpoint, table.c.user_id == user_id,
        )

    def cleanup_expired(self) -> int:
        """Удаляет истекшие записи"""
        now = datetime.now(timezone.utc)
        result = self.session.execute(
            delete(self._idempotency_keys).where(
                self._idempotency_keys.c.tenant_id == self._tenant,
                self._idempotency_keys.c.expires_at <= now
            )
        )
        return result.rowcount


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    raise TypeError(f"Type {type(value)!r} is not JSON serializable")


def _sanitize_json(data: Any) -> Any:
    if isinstance(data, dict):
        return {k: _sanitize_json(v) for k, v in data.items()}
    if isinstance(data, list):
        return [_sanitize_json(v) for v in data]
    if isinstance(data, datetime):
        return data.isoformat()
    if isinstance(data, Decimal):
        return float(data)
    return data
