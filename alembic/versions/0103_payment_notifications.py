"""Bind verified payment notifications to reserved operations and coalesce wake-ups."""

from alembic import op
import sqlalchemy as sa

revision = "0103_payment_notifications"
down_revision = "0102_checkout_shipment_actions"
branch_labels = None
depends_on = None

BINDINGS = "checkout_payment_notification_bindings"
EVENTS = "checkout_payment_notification_events"


def upgrade():
    op.create_table(
        BINDINGS,
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("operation_id", sa.Uuid(), primary_key=True),
        sa.Column("profile_id", sa.Uuid(), nullable=False),
        sa.Column("profile_version", sa.Uuid(), nullable=False),
        sa.Column("binding_hash", sa.LargeBinary(), nullable=False),
        sa.Column("wake_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(("tenant_id", "operation_id"),
                                ("checkout_adapter_operations.tenant_id", "checkout_adapter_operations.id"),
                                ondelete="CASCADE"),
        sa.ForeignKeyConstraint(("tenant_id", "profile_id", "profile_version"),
                                ("checkout_adapter_profiles.tenant_id", "checkout_adapter_profiles.profile_id",
                                 "checkout_adapter_profiles.version")),
        sa.UniqueConstraint("tenant_id", "profile_id", "profile_version", "binding_hash"),
        sa.CheckConstraint("octet_length(binding_hash) = 32"),
    )
    op.create_index("ix_checkout_payment_notification_wake", BINDINGS, ["tenant_id", "wake_at", "operation_id"],
                    postgresql_where=sa.text("wake_at IS NOT NULL"))
    op.create_table(
        EVENTS,
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("operation_id", sa.Uuid(), primary_key=True),
        sa.Column("event_hash", sa.LargeBinary(), primary_key=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(("tenant_id", "operation_id"),
                                (f"{BINDINGS}.tenant_id", f"{BINDINGS}.operation_id"), ondelete="CASCADE"),
        sa.CheckConstraint("octet_length(event_hash) = 32"),
    )
    scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
    for table in (BINDINGS, EVENTS):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY {table}_tenant ON {table} USING ({scope}) WITH CHECK ({scope})")


def downgrade():
    op.drop_table(EVENTS)
    op.drop_table(BINDINGS)
