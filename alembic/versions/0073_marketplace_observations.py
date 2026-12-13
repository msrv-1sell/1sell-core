"""Store the last marketplace status observation for an order."""

import sqlalchemy as sa
from alembic import op

revision = "0073_marketplace_observations"
down_revision = "0072_storefront_appearance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "marketplace_order_observations",
        sa.Column("order_id", sa.String(64), primary_key=True),
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("channel", sa.String(32), primary_key=True),
        sa.Column("observed_status", sa.String(32), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "order_id"], ["orders.tenant_id", "orders.id"], ondelete="CASCADE",
            name="fk_marketplace_observation_order",
        ),
        sa.CheckConstraint("outcome IN ('updated', 'unchanged', 'stale')", name="ck_marketplace_observation_outcome"),
    )
    op.execute("ALTER TABLE marketplace_order_observations ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE marketplace_order_observations FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY store_isolation ON marketplace_order_observations
        USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
        WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
    """)


def downgrade() -> None:
    op.drop_table("marketplace_order_observations")
