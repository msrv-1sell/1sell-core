"""Reserve neutral refund allocations before dispatch and preserve receipt history."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0100_checkout_refunds"
down_revision = "0099_checkout_logistics"
branch_labels = None
depends_on = None

REFUNDS = "checkout_adapter_refunds"
RECEIPTS = "checkout_adapter_receipt_events"


def upgrade():
    op.add_column("checkout_adapter_operations", sa.Column("refund_basis", JSONB, nullable=True))
    op.create_unique_constraint("uq_checkout_adapter_operation_scope", "checkout_adapter_operations", ["tenant_id","id"])
    op.create_table(REFUNDS,
                    sa.Column("id", sa.Uuid(), primary_key=True), sa.Column("tenant_id", sa.Text(), nullable=False),
                    sa.Column("payment_id", sa.Uuid(), nullable=False),
                    sa.Column("key_hash", sa.String(64), nullable=False), sa.Column("selection", JSONB, nullable=False),
                    sa.Column("allocations", JSONB, nullable=False), sa.Column("minor_amount", sa.BigInteger(), nullable=False),
                    sa.Column("actor_id", sa.BigInteger(), nullable=False), sa.Column("result", JSONB, nullable=True),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
                    sa.ForeignKeyConstraint(("tenant_id", "payment_id"),
                                            ("checkout_adapter_operations.tenant_id", "checkout_adapter_operations.id"),
                                            ondelete="RESTRICT"),
                    sa.UniqueConstraint("tenant_id", "payment_id", "key_hash"), sa.CheckConstraint("minor_amount>0"))
    op.create_table(RECEIPTS,
                    sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
                    sa.Column("tenant_id", sa.Text(), nullable=False), sa.Column("operation_id", sa.Uuid(), nullable=False),
                    sa.Column("kind", sa.Text(), nullable=False), sa.Column("status", sa.Text(), nullable=False),
                    sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
                    sa.CheckConstraint("kind IN ('payment','refund')"), sa.CheckConstraint("status IN ('pending','succeeded','cancelled')"))
    op.create_index("ix_checkout_adapter_receipt_scope", RECEIPTS, ["tenant_id","kind","operation_id","id"])
    for table in (REFUNDS, RECEIPTS):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY {table}_tenant ON {table} USING (tenant_id=NULLIF(current_setting('app.tenant_id',true),''))
            WITH CHECK (tenant_id=NULLIF(current_setting('app.tenant_id',true),''))
        """)


def downgrade():
    for table in (REFUNDS, RECEIPTS, "checkout_adapter_operations"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM {REFUNDS}) OR EXISTS (SELECT FROM {RECEIPTS})
               OR EXISTS (SELECT FROM checkout_adapter_operations WHERE refund_basis IS NOT NULL) THEN
                RAISE EXCEPTION 'checkout_refund_history_required';
            END IF;
        END $$
    """)
    op.drop_table(RECEIPTS)
    op.drop_table(REFUNDS)
    op.drop_constraint("uq_checkout_adapter_operation_scope", "checkout_adapter_operations", type_="unique")
    op.drop_column("checkout_adapter_operations", "refund_basis")
    op.execute("ALTER TABLE checkout_adapter_operations FORCE ROW LEVEL SECURITY")
