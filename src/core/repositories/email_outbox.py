from __future__ import annotations

from datetime import datetime, timedelta, timezone
from sqlalchemy import MetaData, Table, func, or_, select, update
from sqlalchemy.orm import Session


EMAIL_LINK_TTLS = {
    "signup_verification": timedelta(minutes=10),
    "seller_legal_verification": timedelta(minutes=10),
    "password_reset": timedelta(minutes=30),
    "guest_order_link": timedelta(days=30),
}


def email_expired(message: dict) -> bool:
    ttl = EMAIL_LINK_TTLS.get(message["template"])
    return ttl is not None and message["created_at"] + ttl <= datetime.now(timezone.utc)


class EmailOutboxRepository:
    def __init__(self, session: Session) -> None:
        self.session = session
        self._tenant = func.current_setting("app.tenant_id", True)
        md = MetaData()
        self._table = Table("email_outbox", md, autoload_with=session.connection())

    def enqueue(self, to_email: str, subject: str, body: str, locale: str, template: str, payload: dict | None = None, priority: int = 10) -> int:
        """
        Добавляет письмо в очередь отправки
        
        Args:
            to_email: Адрес получателя
            subject: Тема письма
            body: Текст письма
            locale: Локаль
            template: Имя шаблона
            payload: Дополнительные данные (JSON)
            priority: Приоритет письма (1 = высокий, 10 = обычный)
        """
        res = self.session.execute(
            self._table.insert().values(
                tenant_id=self._tenant,
                to_email=to_email,
                subject=subject,
                body=body,
                locale=locale,
                template=template,
                payload=payload or {},
                priority=priority,
            )
        )
        return int(res.inserted_primary_key[0])

    def get_pending(
        self, limit: int = 100, priority: int | None = None, *, lock: bool = False, email_id: int | None = None,
    ) -> list[dict]:
        """
        Получает список неотправленных писем из очереди
        
        Args:
            limit: Максимальное количество писем для обработки за раз
            priority: Если указан, возвращает только письма с этим приоритетом
            email_id: Если указан, возвращает только письмо с этим идентификатором
            
        Returns:
            Список словарей с данными писем, отсортированный по приоритету (1 сначала) и дате создания
        """
        query = (
            select(self._table)
            .where(self._table.c.tenant_id == self._tenant, self._table.c.sent_at.is_(None))
            .order_by(self._table.c.priority.asc(), self._table.c.created_at.asc())
            .limit(limit)
        )
        now = datetime.now(timezone.utc)
        for template, ttl in EMAIL_LINK_TTLS.items():
            query = query.where(or_(self._table.c.template != template, self._table.c.created_at > now - ttl))

        if lock:
            query = query.with_for_update(skip_locked=True)
        if priority is not None:
            query = query.where(self._table.c.priority == priority)
        if email_id is not None:
            query = query.where(self._table.c.id == email_id)
        
        rows = (
            self.session.execute(query)
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]

    def mark_as_sent(self, email_id: int) -> bool:
        """
        Помечает письмо как отправленное
        
        Args:
            email_id: ID письма в таблице email_outbox
            
        Returns:
            True если обновление выполнено успешно
        """
        result = self.session.execute(
            update(self._table)
            .where(self._table.c.tenant_id == self._tenant, self._table.c.id == email_id)
            .values(sent_at=datetime.now(timezone.utc))
        )
        return result.rowcount > 0


