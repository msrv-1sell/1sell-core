"""Persist self-service shops and their managed storefront addresses."""

import sqlalchemy as sa
from alembic import op

revision = "0069_saas_self_service"
down_revision = "0068_attribute_import_snapshot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenants", sa.Column("storefront_hostname", sa.String(253)))
    op.add_column("tenants", sa.Column("self_service_owner_id", sa.BigInteger()))
    op.create_foreign_key(
        "fk_tenants_self_service_owner", "tenants", "users", ["self_service_owner_id"], ["id"], ondelete="SET NULL",
    )
    op.create_unique_constraint("uq_tenants_storefront_hostname", "tenants", ["storefront_hostname"])
    op.create_unique_constraint("uq_tenants_self_service_owner", "tenants", ["self_service_owner_id"])
    op.create_table(
        "ai_usage_events",
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("event_id", sa.Uuid(), primary_key=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("tokens", sa.BigInteger(), nullable=False),
        sa.Column("cost_microrubles", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("tokens >= 0 AND cost_microrubles >= 0", name="ck_ai_usage_amounts"),
    )
    op.create_index("ix_ai_usage_tenant_period", "ai_usage_events", ["tenant_id", "occurred_at"])
    op.execute("ALTER TABLE ai_usage_events ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE ai_usage_events FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY store_isolation ON ai_usage_events
        USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
        WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
    """)


def downgrade() -> None:
    op.drop_table("ai_usage_events")
    for column in ("self_service_owner_id", "storefront_hostname"):
        op.drop_column("tenants", column)
