"""Keep test provider profile revisions and sanitized operations under shop RLS."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0079_checkout_provider_profiles"
down_revision = "0078_checkout_shipping_quotes"
branch_labels = None
depends_on = None

PROFILES = "checkout_provider_profiles"
AUDIT = "checkout_provider_audit"


def upgrade() -> None:
    op.create_table(
        PROFILES,
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("version", sa.Uuid(), nullable=False),
        sa.Column("settings", JSONB, nullable=True),
        sa.Column("credentials", sa.LargeBinary(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.UniqueConstraint("tenant_id", "provider", "version", name="uq_checkout_provider_version"),
        sa.CheckConstraint("provider IN ('yookassa', 'cdek')", name="ck_checkout_profile_provider"),
        sa.CheckConstraint("(settings IS NULL) = (credentials IS NULL)", name="ck_checkout_profile_state"),
    )
    op.create_index("ix_checkout_provider_latest", PROFILES, ["tenant_id", "provider", "id"])
    op.create_table(
        AUDIT,
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("result", sa.Text(), nullable=False),
        sa.Column("version", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint("provider IN ('yookassa', 'cdek')", name="ck_checkout_audit_provider"),
        sa.CheckConstraint("action IN ('put', 'check', 'disable')", name="ck_checkout_audit_action"),
        sa.CheckConstraint("result IN ('saved', 'disabled', 'conflict', 'verified', 'format_only', 'rejected', 'unavailable')",
                           name="ck_checkout_audit_result"),
    )
    op.create_index("ix_checkout_provider_audit_scope", AUDIT, ["tenant_id", "provider", "id"])
    scope = "tenant_id = current_setting('app.tenant_id', true)"
    for table in (PROFILES, AUDIT):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY {table}_tenant ON {table} USING ({scope}) WITH CHECK ({scope})")


def downgrade() -> None:
    # The migration owner cannot see other shops through FORCE RLS. Check the
    # whole table while the DDL transaction holds the lock, then drop only an
    # unused feature. Accepted payments may refer to historical versions.
    op.execute(f"ALTER TABLE {PROFILES} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {AUDIT} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM {PROFILES}) OR EXISTS (SELECT FROM {AUDIT}) THEN
                RAISE EXCEPTION 'Checkout provider history exists. Roll back the application with revision 0079 retained.';
            END IF;
        END $$
    """)
    op.drop_table(AUDIT)
    op.drop_table(PROFILES)
