from hashlib import sha256

from sqlalchemy import MetaData, Table, and_, func, or_, select
from sqlalchemy.orm import Session

from ..table_metadata import reflected_tables

from .agent_stock import AgentStockRepository, WAREHOUSE


def token_hash(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


class AgentCheckoutRepository:
    def __init__(self, session: Session, tenant_id: str) -> None:
        self.session = session
        self.tenant_id = tenant_id
        self.metadata = MetaData()

    def table(self, name: str) -> Table:
        return Table(name, self.metadata, autoload_with=self.session.connection())

    def create_grant(self, *, id, token, buyer_id, expires_at, max_amount=None, currency=None):
        grants = self.table("agent_checkout_grants")
        self.session.execute(grants.insert().values(
            id=id, token_hash=token_hash(token), tenant_id=self.tenant_id,
            buyer_id=buyer_id, expires_at=expires_at, max_amount=max_amount, currency=currency,
        ))

    def valid_grant(self, token: str, *, lock=False):
        grants = self.table("agent_checkout_grants")
        query = select(grants).where(
            grants.c.token_hash == token_hash(token),
            grants.c.tenant_id == self.tenant_id,
            grants.c.expires_at > func.clock_timestamp(),
            grants.c.revoked_at.is_(None),
        )
        if lock:
            query = query.with_for_update()
        return self.session.execute(query).mappings().one_or_none()

    def revoke_grant(self, grant_id, buyer_id):
        grants = self.table("agent_checkout_grants")
        return self.session.execute(grants.update().where(
            grants.c.id == grant_id,
            grants.c.tenant_id == self.tenant_id,
            grants.c.buyer_id == buyer_id,
        ).values(
            revoked_at=func.coalesce(grants.c.revoked_at, func.clock_timestamp()),
        ).returning(grants.c.id)).scalar_one_or_none()

    def create_quote(self, *, id, grant, terms, expires_at):
        quotes = self.table("agent_checkout_quotes")
        return self.session.execute(quotes.insert().values(
            id=id, grant_id=grant.id, tenant_id=self.tenant_id, buyer_id=grant.buyer_id,
            terms=terms, expires_at=expires_at,
        ).returning(quotes)).mappings().one()

    def find_quote(self, quote_id, buyer_id, *, grant_id=None, lock=False):
        quotes = self.table("agent_checkout_quotes")
        query = select(quotes).where(
            quotes.c.id == quote_id,
            quotes.c.tenant_id == self.tenant_id,
            quotes.c.buyer_id == buyer_id,
        )
        if grant_id is not None:
            query = query.where(quotes.c.grant_id == grant_id)
        if lock:
            query = query.with_for_update()
        return self.session.execute(query).mappings().one_or_none()

    def confirm_quote(self, quote_id, now):
        quotes = self.table("agent_checkout_quotes")
        self.session.execute(quotes.update().where(
            quotes.c.id == quote_id, quotes.c.tenant_id == self.tenant_id,
        ).values(confirmed_at=now))

    def reserve_purchase(
        self, quote_id, *, order_id, payment_id, provider, shop_id, return_url, secret_ref, reserved_at,
    ):
        quotes = self.table("agent_checkout_quotes")
        self.session.execute(quotes.update().where(
            quotes.c.id == quote_id, quotes.c.tenant_id == self.tenant_id,
        ).values(
            order_id=order_id, payment_id=payment_id, payment_provider=provider,
            payment_shop_id=shop_id, payment_return_url=return_url,
            payment_secret_ref=secret_ref, payment_reserved_at=reserved_at,
        ))

    def catalog_rows(self, offer_ids, skus, *, lock=False):
        offers, products, prices, stocks = reflected_tables(self.session, "offers", "products", "prices", "stocks")
        now = func.clock_timestamp() if lock else func.statement_timestamp()
        query = (
            select(offers.c.id, offers.c.sku, prices.c.amount, prices.c.currency, AgentStockRepository.available_quantity())
            .join_from(offers, products, offers.c.product_id == products.c.id)
            .join(prices, and_(
                prices.c.offer_id == offers.c.id,
                prices.c.price_type == "regular",
                or_(prices.c.valid_from.is_(None), prices.c.valid_from <= now),
                or_(prices.c.valid_to.is_(None), prices.c.valid_to > now),
            ), isouter=not lock)
            .join(stocks, and_(
                stocks.c.offer_id == offers.c.id, stocks.c.warehouse_id == WAREHOUSE,
            ), isouter=not lock)
            .where(
                products.c.tenant_id == self.tenant_id,
                or_(offers.c.id.in_(offer_ids), offers.c.sku.in_(skus)),
            )
        )
        if lock:
            # Read reserved totals in a fresh statement after any wait on stock.
            locked_ids = self.session.scalars(
                query.with_only_columns(stocks.c.id)
                .order_by(stocks.c.offer_id, stocks.c.warehouse_id)
                .with_for_update(of=stocks, key_share=True)
            ).all()
            query = (
                query.where(stocks.c.id.in_(locked_ids))
                .order_by(stocks.c.offer_id, stocks.c.warehouse_id)
                .with_for_update(read=True)
            )
        return self.session.execute(query).mappings().all()
