"""One durable CDEK dispatch claim per tenant and storefront order."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0080_cdek_shipments"
down_revision = "0079_checkout_provider_profiles"
branch_labels = None
depends_on = None

TABLE = "cdek_shipments"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("order_id", sa.String(64), primary_key=True),
        sa.Column("dispatch_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("seller_user_id", sa.BigInteger(), nullable=False),
        sa.Column("profile_version", sa.Uuid()),
        sa.Column("profile_hash", sa.String(64), nullable=False),
        sa.Column("expense", JSONB(), nullable=False),
        sa.Column("shipment_id", sa.Uuid()),
        sa.Column("cdek_number", sa.String(32)),
        sa.Column("status", sa.String(80), nullable=False, server_default="UNKNOWN"),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("label_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("label_id", sa.Uuid()),
        sa.Column("version", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "order_id"], ["orders.tenant_id", "orders.id"], ondelete="RESTRICT"
        ),
        sa.CheckConstraint("cdek_number IS NULL OR cdek_number ~ '^[0-9]{1,32}$'"),
        sa.CheckConstraint("status ~ '^[A-Z_]{1,80}$'"),
        sa.CheckConstraint("profile_hash ~ '^[a-f0-9]{64}$'"),
        sa.CheckConstraint("label_id IS NULL OR (label_requested AND shipment_id IS NOT NULL)"),
        sa.CheckConstraint("NOT cancel_requested OR shipment_id IS NOT NULL"),
    )
    scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY store_isolation ON {TABLE} USING ({scope}) WITH CHECK ({scope})")


def downgrade() -> None:
    # A downgrade must not erase the only record of an attempted external write.
    op.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    if op.get_bind().scalar(sa.text(f"SELECT EXISTS (SELECT FROM {TABLE})")):
        raise RuntimeError("cdek_dispatch_history_required")
    op.drop_table(TABLE)
