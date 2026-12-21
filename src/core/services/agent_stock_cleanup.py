import logging

from sqlalchemy import text

from ..db import session_scope
from ..payments.service import PaymentService
from ..repositories.agent_stock import AgentStockRepository


logger = logging.getLogger(__name__)


def cleanup_agent_stock_once():
    with session_scope() as session:
        due_orders = session.execute(text("""
            SELECT hold.order_id, hold.tenant_id, hold.currency FROM agent_stock_reservations hold
            WHERE hold.state = 'held' AND hold.expires_at <= clock_timestamp()
            AND NOT EXISTS (
                SELECT FROM on_prem_manual_payment_confirmations confirmation
                WHERE confirmation.tenant_id = hold.tenant_id AND confirmation.order_id = hold.order_id
            )
            ORDER BY hold.expires_at
        """)).all()

    for order_id, tenant_id, currency in due_orders:
        try:
            with session_scope(tenant_id=tenant_id) as session:
                if currency is not None:
                    PaymentService(session).expire_storefront_stock(order_id, tenant_id)
                    continue
                quote = session.execute(text("""
                    SELECT * FROM agent_checkout_quotes
                    WHERE order_id = :order_id AND tenant_id = :tenant
                    FOR UPDATE SKIP LOCKED
                """), {"order_id": order_id, "tenant": tenant_id}).one_or_none()
                if quote is not None:
                    hold = AgentStockRepository(session, tenant_id).get(order_id)
                    PaymentService(session).expire_agent_stock(quote, hold)
        except Exception:
            logger.warning("Stock reservation reconciliation failed for order %s", order_id)
