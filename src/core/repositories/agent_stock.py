from datetime import timedelta
from hashlib import sha256
from hmac import compare_digest
import re

from sqlalchemy import literal_column, text

from ..services.unf_stock_reconciliation import record_consumption


WAREHOUSE = "main"
STOCK_HOLD_TTL = timedelta(minutes=15)
GUEST_SESSION_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
ON_PREM_CHECKOUT_KEY_PREFIX = "onprem:"
ON_PREM_MANUAL_CHECKOUT_PREFIX = ON_PREM_CHECKOUT_KEY_PREFIX + "manual:"


def is_on_prem_checkout_hold(hold):
    return bool(hold and hold.checkout_key and hold.checkout_key.startswith(ON_PREM_CHECKOUT_KEY_PREFIX))


def guest_session_matches(hold, supplied):
    return bool(hold and hold.guest_session_valid and hold.guest_session_hash and supplied
                and GUEST_SESSION_PATTERN.fullmatch(supplied)
                and compare_digest(hold.guest_session_hash, sha256(supplied.encode()).hexdigest()))


class AgentStockRepository:
    def __init__(self, session, tenant_id):
        self.session = session
        self.tenant_id = tenant_id

    @staticmethod
    def available_quantity():
        # A due hold still protects stock until payment reconciliation releases or consumes it.
        return literal_column("""
            stocks.qty - COALESCE((
                SELECT SUM(line.qty)
                FROM agent_stock_reservation_items AS line
                JOIN agent_stock_reservations AS hold USING (order_id)
                WHERE hold.tenant_id = products.tenant_id AND hold.state = 'held'
                  AND line.offer_id = stocks.offer_id AND line.warehouse_id = stocks.warehouse_id
            ), 0)
        """).label("qty")

    def hold(self, order_id, quantities, expires_at, *, currency=None, request_hash=None, checkout_key=None):
        self.session.execute(text("""
            INSERT INTO agent_stock_reservations (order_id, tenant_id, expires_at, currency, request_hash, checkout_key)
            VALUES (:order_id, :tenant, :expires_at, :currency, :request_hash, :checkout_key)
        """), {
            "order_id": order_id, "tenant": self.tenant_id, "expires_at": expires_at,
            "currency": currency, "request_hash": request_hash, "checkout_key": checkout_key,
        })
        self.session.execute(text("""
            INSERT INTO agent_stock_reservation_items (order_id, warehouse_id, offer_id, qty)
            VALUES (:order_id, :warehouse, :offer_id, :qty)
        """), [
            {"order_id": order_id, "warehouse": WAREHOUSE, "offer_id": offer_id, "qty": qty}
            for offer_id, qty in quantities.items()
        ])

    @staticmethod
    def check_payment_scope(session, order_id):
        matches = session.scalar(text("""
            SELECT tenant_id IS NOT DISTINCT FROM current_setting('app.tenant_id', true)
            FROM agent_stock_reservations WHERE order_id = :order_id
        """), {"order_id": order_id})
        if matches is False:
            raise ValueError("payment_not_found")
        return matches is True

    def find_checkout(self, checkout_key):
        return self.session.scalar(text("""
            SELECT order_id FROM agent_stock_reservations
            WHERE tenant_id = :tenant AND checkout_key = :checkout_key
        """), {"tenant": self.tenant_id, "checkout_key": checkout_key})

    def get(self, order_id):
        return self.session.execute(text("""
            SELECT hold.*, expires_at <= clock_timestamp() AS due,
                   guest_session_expires_at > clock_timestamp() AS guest_session_valid,
                   json_build_object('total', payment_amount::text, 'currency', currency) AS terms
            FROM agent_stock_reservations AS hold WHERE order_id = :order_id AND tenant_id = :tenant
        """), {"order_id": order_id, "tenant": self.tenant_id}).one_or_none()

    def bind_guest_session(self, order_id, token_hash, expires_at):
        self.session.execute(text("""
            UPDATE agent_stock_reservations
            SET guest_session_hash = :token_hash, guest_session_expires_at = :expires_at
            WHERE order_id = :order_id AND tenant_id = :tenant
        """), {
            "order_id": order_id, "tenant": self.tenant_id,
            "token_hash": token_hash, "expires_at": expires_at,
        })

    def reserve_payment(self, order_id, payment_id, amount, config):
        self.session.execute(text("""
            UPDATE agent_stock_reservations
            SET payment_id = :payment_id, payment_provider = :provider, payment_amount = :amount,
                payment_shop_id = :shop_id, payment_return_url = :return_url,
                payment_secret_ref = :secret_ref, payment_reserved_at = clock_timestamp()
            WHERE order_id = :order_id AND tenant_id = :tenant
        """), {
            "order_id": order_id, "tenant": self.tenant_id, "payment_id": payment_id,
            "amount": amount, "provider": config.provider, "shop_id": config.shop_id,
            "return_url": config.return_url, "secret_ref": config.secret_ref,
        })

    def mark_dispatch(self, order_id):
        self.session.execute(text("""
            UPDATE agent_stock_reservations SET dispatch_started = true
            WHERE order_id = :order_id AND tenant_id = :tenant AND state = 'held'
              AND expires_at > clock_timestamp() AND NOT dispatch_started
        """), {"order_id": order_id, "tenant": self.tenant_id})

    def settle(self, order_id, state):
        params = {"order_id": order_id, "tenant": self.tenant_id, "state": state}
        changed = self.session.execute(text("""
            UPDATE agent_stock_reservations SET state = :state
            WHERE order_id = :order_id AND tenant_id = :tenant AND state = 'held'
            RETURNING order_id
        """), params).scalar_one_or_none()
        if changed is None or state != "consumed":
            return

        # Use the same lock order as purchase. Imports write the same stock rows.
        rows = self.session.execute(text("""
            SELECT stocks.id, line.qty
            FROM agent_stock_reservation_items AS line
            JOIN stocks USING (warehouse_id, offer_id)
            JOIN offers ON offers.id = stocks.offer_id
            JOIN products ON products.id = offers.product_id
            WHERE line.order_id = :order_id AND products.tenant_id = :tenant
            ORDER BY stocks.offer_id, stocks.warehouse_id
            FOR NO KEY UPDATE OF stocks
        """), params).all()
        if rows:
            self.session.execute(text("""
                UPDATE stocks
                SET qty = GREATEST(qty - :qty, 0), updated_at = clock_timestamp()
                WHERE id = :id
            """), [row._asdict() for row in rows])
            record_consumption(self.session, self.tenant_id, order_id, rows)
