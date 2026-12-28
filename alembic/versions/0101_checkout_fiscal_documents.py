"""Preserve accepted checkout accounting and independent fiscal documents."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0101_checkout_fiscal_documents"
down_revision = "0100_checkout_refunds"
branch_labels = None
depends_on = None

ACCEPTANCES = "checkout_fiscal_acceptances"
DOCUMENTS = "checkout_fiscal_documents"


def upgrade():
    op.create_table(
        ACCEPTANCES,
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("order_id", sa.Text(), primary_key=True),
        sa.Column("basis", JSONB, nullable=False),
    )
    op.create_unique_constraint("uq_checkout_refund_scope", "checkout_adapter_refunds", ["tenant_id", "id"])
    op.create_table(
        DOCUMENTS,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("order_id", sa.Text(), nullable=False),
        sa.Column("payment_id", sa.Uuid(), nullable=False),
        sa.Column("refund_id", sa.Uuid(), nullable=True),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("minor_units", sa.BigInteger(), nullable=False),
        sa.Column("scale", sa.SmallInteger(), nullable=False),
        sa.Column("recipient", sa.LargeBinary(), nullable=True),
        sa.Column("fiscal_external_id", sa.String(64), nullable=True),
        sa.Column("allocations", JSONB, nullable=True),
        sa.Column("registration", sa.Text(), nullable=False, server_default="unknown"),
        sa.Column("delivery", sa.Text(), nullable=False, server_default="unknown"),
        sa.Column("observe_delivery", sa.Boolean(), nullable=False),
        sa.Column("dispatch", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.ForeignKeyConstraint(("tenant_id", "order_id"), (f"{ACCEPTANCES}.tenant_id", f"{ACCEPTANCES}.order_id")),
        sa.ForeignKeyConstraint(("tenant_id", "payment_id"),
                                ("checkout_adapter_operations.tenant_id", "checkout_adapter_operations.id")),
        sa.ForeignKeyConstraint(("tenant_id", "refund_id"),
                                ("checkout_adapter_refunds.tenant_id", "checkout_adapter_refunds.id")),
        sa.CheckConstraint("purpose IN ('sale','prepayment','settlement','refund')"),
        sa.CheckConstraint("(purpose = 'refund') = (refund_id IS NOT NULL)"),
        sa.CheckConstraint("(purpose IN ('sale','prepayment')) = (recipient IS NOT NULL)"),
        sa.CheckConstraint("(purpose = 'settlement') = (allocations IS NOT NULL)"),
        sa.CheckConstraint("minor_units > 0 AND scale BETWEEN 0 AND 2"),
        sa.CheckConstraint("registration IN ('unknown','pending','registered','failed')"),
        sa.CheckConstraint("delivery IN ('unknown','pending','delivered','failed')"),
        sa.CheckConstraint("dispatch IN ('linked','queued','in_flight','closed','blocked')"),
    )
    op.create_index("ix_checkout_fiscal_docs_order", DOCUMENTS, ["tenant_id", "order_id", "created_at", "id"])
    op.create_index("uq_checkout_fiscal_docs_payment", DOCUMENTS, ["tenant_id", "payment_id", "purpose"], unique=True,
                    postgresql_where=sa.text("refund_id IS NULL"))
    op.create_index("uq_checkout_fiscal_docs_refund", DOCUMENTS, ["tenant_id", "refund_id"], unique=True,
                    postgresql_where=sa.text("refund_id IS NOT NULL"))
    op.create_index("uq_checkout_fiscal_docs_reference", DOCUMENTS, ["tenant_id", "payment_id", "fiscal_external_id"],
                    unique=True, postgresql_where=sa.text("fiscal_external_id IS NOT NULL"))
    for table in (ACCEPTANCES, DOCUMENTS):
        scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY {table}_tenant ON {table} USING ({scope}) WITH CHECK ({scope})")


def downgrade():
    for table in (ACCEPTANCES, DOCUMENTS):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM {ACCEPTANCES}) OR EXISTS (SELECT FROM {DOCUMENTS}) THEN
                RAISE EXCEPTION 'checkout_fiscal_history_required';
            END IF;
        END $$
    """)
    op.drop_table(DOCUMENTS)
    op.drop_constraint("uq_checkout_refund_scope", "checkout_adapter_refunds", type_="unique")
    op.drop_table(ACCEPTANCES)
