"""Keep operator legal verification and bank reconciliation outside hosting entitlements."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0085_paid_legal_evidence"
down_revision = "0084_seller_legal_receipts"
branch_labels = None
depends_on = None

OFFERS = "hosting_legal_verifications"
SETTLEMENTS = "hosting_invoice_settlements"


def upgrade():
    op.create_table(
        OFFERS,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("plan", sa.Text(), nullable=False),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("evidence_sha256", sa.String(64), nullable=False),
        sa.Column("signer_sha256", sa.String(64), nullable=False),
        sa.Column("claims", JSONB, nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.UniqueConstraint("tenant_id", "plan", "sequence"),
        sa.CheckConstraint("plan IN ('pro', 'enterprise') AND sequence > 0"),
    )
    op.create_unique_constraint("uq_hosting_invoice_tenant_id", "hosting_invoices", ["tenant_id", "id"])
    op.create_table(
        SETTLEMENTS,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("invoice_id", sa.Uuid(), nullable=False),
        sa.Column("operation", sa.Text(), nullable=False),
        sa.Column("bank_operation_id", sa.String(128), nullable=False, unique=True),
        sa.Column("original_operation_id", sa.String(128)),
        sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("booked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evidence_sha256", sa.String(64), nullable=False),
        sa.Column("signer_sha256", sa.String(64), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.ForeignKeyConstraint(["tenant_id", "invoice_id"], ["hosting_invoices.tenant_id", "hosting_invoices.id"],
                                ondelete="RESTRICT"),
        sa.UniqueConstraint("tenant_id", "invoice_id", "operation"),
        sa.CheckConstraint("amount_kopecks > 0 AND operation IN ('receipt', 'refund')"),
        sa.CheckConstraint("(original_operation_id IS NOT NULL) = (operation = 'refund')"),
    )
    scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
    for table in (OFFERS, SETTLEMENTS):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY tenant_read ON {table} FOR SELECT USING ({scope})")
        op.execute(f"CREATE POLICY tenant_append ON {table} FOR INSERT WITH CHECK ({scope})")


def downgrade():
    # The preceding version cannot represent the evidence or its history.
    for table in (OFFERS, SETTLEMENTS):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM {OFFERS}) OR EXISTS (SELECT FROM {SETTLEMENTS}) THEN
                RAISE EXCEPTION 'hosting_legal_evidence_history_required';
            END IF;
        END $$
    """)
    op.drop_table(SETTLEMENTS)
    op.drop_constraint("uq_hosting_invoice_tenant_id", "hosting_invoices", type_="unique")
    op.drop_table(OFFERS)
