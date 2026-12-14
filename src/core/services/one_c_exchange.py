"""Tenant-scoped HTTP exchange signals from explicitly labelled 1C credentials."""

import logging

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from ..db import session_scope

LOGGER = logging.getLogger(__name__)
OPERATIONS = {
    ("POST", "/api/v1/products:batch"): "products",
    ("POST", "/api/v1/offers:batch"): "offers",
    ("POST", "/api/v1/prices:batch"): "prices",
    ("POST", "/api/v1/stocks:batch"): "stocks",
    ("GET", "/api/v1/orders"): "orders",
    ("GET", "/api/v1/integrations/orders"): "orders",
    ("GET", "/api/v1/orders/export"): "orders_export",
    ("PATCH", "/api/v1/orders/statuses:batch"): "order_statuses",
}


def record_exchange(tenant_id: str, operation: str, status: int) -> None:
    try:
        with session_scope(tenant_id=tenant_id) as session:
            session.execute(text("""
                INSERT INTO one_c_exchange_status
                    (tenant_id, operation, last_attempt_at, last_success_at, last_http_status)
                VALUES (:tenant, :operation, statement_timestamp(),
                        CASE WHEN :success THEN statement_timestamp() END, :status)
                ON CONFLICT (tenant_id, operation) DO UPDATE SET
                    last_attempt_at = EXCLUDED.last_attempt_at,
                    last_success_at = coalesce(EXCLUDED.last_success_at, one_c_exchange_status.last_success_at),
                    last_http_status = EXCLUDED.last_http_status
                WHERE one_c_exchange_status.last_attempt_at <= EXCLUDED.last_attempt_at
            """), {"tenant": tenant_id, "operation": operation, "status": status, "success": 200 <= status < 300})
    except SQLAlchemyError:
        LOGGER.warning("1C exchange status could not be recorded", extra={"operation": operation})
