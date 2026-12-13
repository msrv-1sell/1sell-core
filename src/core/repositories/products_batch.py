from __future__ import annotations

from uuid import uuid4

from sqlalchemy import Table
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ..catalog_attributes import catalog_attributes, imported_attributes
from ..catalog_media import update_catalog_images
from .batch import BatchRepository


class ProductBatchRepository(BatchRepository):
    def __init__(self, session: Session, tenant_id: str) -> None:
        super().__init__(session, tenant_id, "products:batch")
        self.products = Table("products", self.metadata, autoload_with=session.connection())

    def upsert(self, external_id: str, product_id: str | None, values: dict) -> str:
        if "attributes" in values:
            values = {**values, "attribute_import_snapshot": catalog_attributes(values["attributes"])}
        statement = insert(self.products).values(
            id=product_id or uuid4().hex, tenant_id=self.tenant_id, external_id=external_id, **values,
        )
        changes = dict(values)
        if "attributes" in changes:
            changes["attributes"] = imported_attributes(
                statement.excluded.attributes, self.products.c.seller_attribute_overrides,
            )
        if "images" in changes:
            changes["images"] = update_catalog_images(self.products.c.images, statement.excluded.images)
        return self.session.execute(
            statement.on_conflict_do_update(
                index_elements=[self.products.c.tenant_id, self.products.c.external_id],
                set_=changes,
            )
            .returning(self.products.c.id)
        ).scalar_one()
