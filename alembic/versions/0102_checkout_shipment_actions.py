"""Preserve cancel and label intent before any external write."""

from alembic import op
import sqlalchemy as sa

revision = "0102_checkout_shipment_actions"
down_revision = "0101_checkout_fiscal_documents"
branch_labels = None
depends_on = None

ACTIONS = "checkout_shipment_actions"


def upgrade():
    op.create_table(
        ACTIONS,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("shipment_operation_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("shipment_ref", sa.Text(), nullable=False),
        sa.Column("action_ref", sa.Text()),
        sa.Column("status", sa.Text(), nullable=False, server_default="unknown"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(("tenant_id", "shipment_operation_id"),
                                ("checkout_adapter_operations.tenant_id", "checkout_adapter_operations.id")),
        sa.UniqueConstraint("tenant_id", "shipment_operation_id", "action"),
        sa.CheckConstraint("action IN ('cancel', 'label')"),
        sa.CheckConstraint("status IN ('unknown', 'pending', 'succeeded', 'failed')"),
        sa.CheckConstraint("claimed_at IS NOT NULL OR (status = 'unknown' AND action_ref IS NULL)"),
    )
    op.create_index("ix_checkout_shipment_actions_sweep", ACTIONS, ["tenant_id", "created_at", "id"],
                    postgresql_where=sa.text("claimed_at IS NOT NULL AND status IN ('unknown', 'pending')"))
    scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
    op.execute(f"ALTER TABLE {ACTIONS} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {ACTIONS} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY {ACTIONS}_tenant ON {ACTIONS} USING ({scope}) WITH CHECK ({scope})")


def downgrade():
    op.execute(f"ALTER TABLE {ACTIONS} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM {ACTIONS}) THEN
                RAISE EXCEPTION 'checkout_shipment_action_history_required';
            END IF;
        END $$
    """)
    op.drop_table(ACTIONS)
