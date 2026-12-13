"""Persist seller edits and deletions independently of the catalog feed."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision = "0067_seller_attribute_overrides"
down_revision = "0066_connector_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("products", "offers"):
        op.add_column(
            table,
            sa.Column("seller_attribute_overrides", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        )


def downgrade() -> None:
    for table in ("offers", "products"):
        op.drop_column(table, "seller_attribute_overrides")
