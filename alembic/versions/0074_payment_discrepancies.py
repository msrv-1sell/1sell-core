"""Retain open and resolved test payment reconciliation discrepancies."""

import sqlalchemy as sa
from alembic import op

revision = "0074_payment_discrepancies"
down_revision = "0073_marketplace_observations"
branch_labels = None
depends_on = None

TABLE = "payment_discrepancies"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("order_id", sa.String(64), nullable=False),
        sa.Column("operation", sa.String(16), nullable=False),
        sa.Column("operation_id", sa.String(64), nullable=False),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("operation IN ('payment', 'refund')", name="ck_payment_discrepancy_operation"),
        sa.CheckConstraint("reason = 'invalid_response'", name="ck_payment_discrepancy_reason"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "order_id"], ["orders.tenant_id", "orders.id"], ondelete="CASCADE",
            name="fk_payment_discrepancy_order",
        ),
    )
    op.create_index(
        "uq_payment_discrepancy_open", TABLE, ["tenant_id", "order_id", "operation", "operation_id"],
        unique=True, postgresql_where=sa.text("resolved_at IS NULL"),
    )
    op.create_index("ix_payment_discrepancy_history", TABLE, ["tenant_id", "last_seen_at", "id"])
    op.create_index("ix_payment_discrepancy_order", TABLE, ["tenant_id", "order_id"])
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        CREATE POLICY store_isolation ON {TABLE}
        USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
        WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
    """)


def downgrade() -> None:
    op.drop_table(TABLE)
