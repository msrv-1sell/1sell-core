from uuid import uuid4

from sqlalchemy import Table, func, select
from sqlalchemy.dialects.postgresql import insert

from ..catalog_attributes import catalog_attributes, imported_attributes
from ..catalog_media import update_catalog_images
from ..media_scope import validate_managed_media
from ..services.hosting import HostingSkuLimitReached, sku_slot_available
from ..services.unf_stock_reconciliation import lock_snapshot_batch, protect_snapshot
from .batch import BatchRepository


class OfferBatchRepository(BatchRepository):
    _guarded_stock_scopes: frozenset[tuple[str, str]] | None = None

    def table(self, name):
        return Table(name, self.metadata, autoload_with=self.session.connection())

    def upsert_offer(self, offer):
        products = self.table("products")
        self.require_owned(
            select(products.c.id).where(
                products.c.id == offer.product_id,
                products.c.tenant_id == self.tenant_id,
            ),
            "Product not found",
        )
        fields = {"barcode", "attributes", "dimensions", "weight", "images", "videos", "description_md"}
        values = offer.model_dump(include=fields, exclude_unset=True)
        for field in ("images", "videos"):
            validate_managed_media(values.get(field), self.tenant_id)
        if "attributes" in values and values["attributes"] is None:
            values["attributes"] = {}
        if "attributes" in values:
            values["attribute_import_snapshot"] = catalog_attributes(values["attributes"])
        if not sku_slot_available(self.session, self.tenant_id, offer.product_id, offer.sku):
            raise HostingSkuLimitReached
        return self.upsert(
            "offers", {"product_id": offer.product_id, "sku": offer.sku},
            values, offer.updated_at, id=offer.id or uuid4().hex,
        )

    def upsert_price(self, price):
        self.require_owned_offer(price.offer_id)
        values = price.model_dump(include={"vat", "valid_from", "valid_to"}, exclude_unset=True)
        values.update(amount=price.amount, currency=price.currency if price.currency is not None else "RUB")
        self.upsert(
            "prices", {"offer_id": price.offer_id, "price_type": price.price_type},
            values, price.updated_at,
        )

    def prepare_stock_updates(self, rows):
        self._guarded_stock_scopes = lock_snapshot_batch(self.session, self.tenant_id, rows)

    def upsert_stock(self, stock):
        self.require_owned_offer(stock.offer_id)
        scope = (stock.offer_id, stock.warehouse_id)
        if self._guarded_stock_scopes is None or scope in self._guarded_stock_scopes:
            protect_snapshot(self.session, self.tenant_id, stock.offer_id, stock.warehouse_id, stock.qty)
        self.upsert(
            "stocks", {"warehouse_id": stock.warehouse_id, "offer_id": stock.offer_id},
            {"qty": stock.qty}, stock.updated_at,
        )

    def require_owned_offer(self, offer_id):
        offers = self.table("offers")
        products = self.table("products")
        self.require_owned(
            select(offers.c.id).join(products, offers.c.product_id == products.c.id).where(
                offers.c.id == offer_id, products.c.tenant_id == self.tenant_id,
            ),
            "Offer not found",
        )

    def require_owned(self, query, message):
        if self.session.execute(query).scalar_one_or_none() is None:
            raise ValueError(message)

    def upsert(self, name, key, values, updated_at, **insert_only):
        table = self.table(name)
        values["updated_at"] = updated_at if updated_at is not None else func.clock_timestamp()
        statement = insert(table).values(**key, **values, **insert_only)
        changes = {field: statement.excluded[field] for field in values}
        if "attributes" in changes:
            changes["attributes"] = imported_attributes(statement.excluded.attributes, table.c.seller_attribute_overrides)
        if "images" in changes:
            changes["images"] = update_catalog_images(table.c.images, statement.excluded.images)
        return self.session.execute(
            statement.on_conflict_do_update(
                index_elements=[table.c[field] for field in key],
                set_=changes,
            ).returning(table.c.id)
        ).scalar_one()
