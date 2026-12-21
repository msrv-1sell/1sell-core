"""Store local checkout terms and append-only manual payment confirmations."""

import sqlalchemy as sa
from alembic import op


revision = "0086_on_prem_manual_payments"
down_revision = "0085_paid_legal_evidence"
branch_labels = None
depends_on = None

SETTINGS = "on_prem_manual_payment_settings"
SNAPSHOTS = "on_prem_manual_payment_snapshots"
CONFIRMATIONS = "on_prem_manual_payment_confirmations"


def upgrade():
    op.create_table(
        SETTINGS,
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("receipt_enabled", sa.Boolean(), nullable=False),
        sa.Column("receipt_hours", sa.Integer(), nullable=False),
        sa.Column("transfer_enabled", sa.Boolean(), nullable=False),
        sa.Column("transfer_hours", sa.Integer(), nullable=False),
        sa.Column("transfer_instructions", sa.Text()),
        sa.Column("transfer_require_confirmation", sa.Boolean(), nullable=False),
        sa.CheckConstraint("tenant_id = 'default' AND version >= 1"),
        sa.CheckConstraint("receipt_enabled OR transfer_enabled"),
        sa.CheckConstraint("receipt_hours BETWEEN 1 AND 720 AND transfer_hours BETWEEN 1 AND 720"),
        sa.CheckConstraint("length(transfer_instructions) <= 4000"),
        sa.CheckConstraint("NOT transfer_enabled OR coalesce(length(btrim(transfer_instructions)), 0) > 0"),
    )
    op.execute(f"""
        INSERT INTO {SETTINGS}
            (tenant_id, version, receipt_enabled, receipt_hours, transfer_enabled, transfer_hours, transfer_require_confirmation)
        VALUES ('default', 1, TRUE, 24, FALSE, 72, TRUE)
    """)
    op.create_table(
        SNAPSHOTS,
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("order_id", sa.String(64), primary_key=True),
        sa.Column("method", sa.Text(), nullable=False),
        sa.Column("settings_version", sa.BigInteger(), nullable=False),
        sa.Column("reserve_hours", sa.Integer(), nullable=False),
        sa.Column("reserve_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("instructions", sa.Text()),
        sa.Column("require_confirmation_before_packing", sa.Boolean(), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id", "order_id"], ["orders.tenant_id", "orders.id"], ondelete="RESTRICT"),
        sa.CheckConstraint("tenant_id = 'default' AND settings_version >= 1 AND reserve_hours BETWEEN 1 AND 720"),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$' AND amount >= 0"),
        sa.CheckConstraint("""
            (method = 'on_receipt' AND instructions IS NULL AND NOT require_confirmation_before_packing)
            OR (method = 'bank_transfer' AND amount > 0
                AND coalesce(length(btrim(instructions)), 0) BETWEEN 1 AND 4000)
        """),
    )
    op.create_table(
        CONFIRMATIONS,
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("order_id", sa.String(64), primary_key=True),
        sa.Column("actor_user_id", sa.BigInteger(), nullable=False),
        sa.Column("key_sha256", sa.String(64), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.ForeignKeyConstraint(["tenant_id", "order_id"], [f"{SNAPSHOTS}.tenant_id", f"{SNAPSHOTS}.order_id"],
                                ondelete="RESTRICT"),
        sa.CheckConstraint("actor_user_id > 0 AND amount > 0 AND currency ~ '^[A-Z]{3}$' AND key_sha256 ~ '^[a-f0-9]{64}$'"),
    )
    scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
    for table in (SETTINGS, SNAPSHOTS, CONFIRMATIONS):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY tenant_read ON {table} FOR SELECT USING ({scope})")
    op.execute(f"CREATE POLICY tenant_update ON {SETTINGS} FOR UPDATE USING ({scope}) WITH CHECK ({scope})")
    for table in (SNAPSHOTS, CONFIRMATIONS):
        op.execute(f"CREATE POLICY tenant_append ON {table} FOR INSERT WITH CHECK ({scope})")


def downgrade():
    # Lock and check history as the migration owner, independently of tenant scope.
    for table in (SETTINGS, SNAPSHOTS, CONFIRMATIONS):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(f"""
        DO $$ BEGIN
            IF NOT EXISTS (
                SELECT FROM {SETTINGS} WHERE version = 1 AND receipt_enabled AND receipt_hours = 24
                  AND NOT transfer_enabled AND transfer_hours = 72 AND transfer_instructions IS NULL
                  AND transfer_require_confirmation
            ) OR EXISTS (SELECT FROM {SNAPSHOTS}) OR EXISTS (SELECT FROM {CONFIRMATIONS}) THEN
                RAISE EXCEPTION 'on_prem_manual_payment_history_required';
            END IF;
        END $$
    """)
    for table in (CONFIRMATIONS, SNAPSHOTS, SETTINGS):
        op.drop_table(table)
