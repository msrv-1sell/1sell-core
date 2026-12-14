"""Store short-lived carrier quotes separate from order delivery snapshots."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0078_checkout_shipping_quotes"
down_revision = "0077_sync_retry_rollback"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "checkout_shipping_quotes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("terms_version", sa.Text(), nullable=False),
        sa.Column("profile_hash", sa.String(64), nullable=False),
        sa.Column("items", JSONB, nullable=False),
        sa.Column("quote", JSONB, nullable=False),
    )
    op.create_index("ix_checkout_shipping_quotes_expiry", "checkout_shipping_quotes", ["tenant_id", "expires_at"])
    op.create_table(
        "checkout_shipping_rate",
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("minute", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.SmallInteger(), nullable=False),
    )
    scope = "tenant_id = current_setting('app.tenant_id', true)"
    for table in ("checkout_shipping_quotes", "checkout_shipping_rate"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY {table}_tenant ON {table} USING ({scope}) WITH CHECK ({scope})")


def downgrade() -> None:
    op.drop_table("checkout_shipping_rate")
    op.drop_table("checkout_shipping_quotes")
