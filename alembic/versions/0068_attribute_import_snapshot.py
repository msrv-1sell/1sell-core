"""Keep the latest supplied product and SKU attributes for seller resets."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision = "0068_attribute_import_snapshot"
down_revision = "0067_seller_attribute_overrides"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("products", "offers"):
        op.add_column(table, sa.Column("attribute_import_snapshot", JSONB))


def downgrade() -> None:
    for table in ("offers", "products"):
        op.drop_column(table, "attribute_import_snapshot")
