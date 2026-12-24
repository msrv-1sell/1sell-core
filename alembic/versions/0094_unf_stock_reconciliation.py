"""Fence absolute stock imports for explicitly registered UNF stock rows."""

import sqlalchemy as sa

from alembic import op

revision = "0094_unf_stock_reconciliation"
down_revision = "0093_yookassa_refund_receipts"
branch_labels = None
depends_on = None

GUARDS = "unf_stock_guards"
MOVEMENTS = "unf_stock_movements"


def upgrade():
    op.create_table(
        GUARDS,
        sa.Column("stock_id", sa.Integer(), sa.ForeignKey("stocks.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("revision > 0"),
        sa.UniqueConstraint("tenant_id", "stock_id"),
    )
    op.create_table(
        MOVEMENTS,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("stock_id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("order_id", sa.String(64), nullable=False),
        sa.Column("qty", sa.Numeric(12, 3), nullable=False),
        sa.Column("reflected_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("qty > 0"),
        sa.ForeignKeyConstraint(
            ("tenant_id", "stock_id"), (f"{GUARDS}.tenant_id", f"{GUARDS}.stock_id"), ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("tenant_id", "order_id"), ("orders.tenant_id", "orders.id"), ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("stock_id", "order_id"),
    )
    for table in (GUARDS, MOVEMENTS):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
        for action in ("SELECT", "INSERT", "UPDATE"):
            clauses = f"WITH CHECK ({scope})" if action == "INSERT" else f"USING ({scope})"
            if action == "UPDATE":
                clauses += f" WITH CHECK ({scope})"
            op.execute(f"CREATE POLICY tenant_{action.lower()} ON {table} FOR {action} {clauses}")


def downgrade():
    op.execute(f"ALTER TABLE {GUARDS} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM {GUARDS}) THEN
                RAISE EXCEPTION 'unf_stock_guard_history_required';
            END IF;
        END $$;
    """)
    op.drop_table(MOVEMENTS)
    op.drop_table(GUARDS)
