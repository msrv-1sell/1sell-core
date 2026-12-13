"""Persist shop agent policies, delegated access and 1C exchange signals."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0071_seller_agent_access"
down_revision = "0070_ai_token_budget"
branch_labels = None
depends_on = None

SCOPED_TABLES = ("seller_agent_access", "seller_mcp_grants", "one_c_exchange_status")


def upgrade() -> None:
    op.add_column("api_keys", sa.Column("integration_source", sa.String(12)))
    op.create_check_constraint("ck_api_keys_integration_source", "api_keys", "integration_source IS NULL OR integration_source = '1c'")
    op.create_table(
        "seller_agent_access",
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("blocks", ARRAY(sa.Text()), nullable=False),
    )
    op.create_table(
        "seller_mcp_grants",
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("subject_user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("blocks", ARRAY(sa.Text()), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("tenant_id", "token_hash", name="uq_seller_mcp_grant_token"),
    )
    op.create_table(
        "one_c_exchange_status",
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("operation", sa.String(24), primary_key=True),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_success_at", sa.DateTime(timezone=True)),
        sa.Column("last_http_status", sa.SmallInteger(), nullable=False),
    )
    for table in SCOPED_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        predicate = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
        op.execute(f"CREATE POLICY store_isolation ON {table} USING ({predicate}) WITH CHECK ({predicate})")


def downgrade() -> None:
    for table in reversed(SCOPED_TABLES):
        op.drop_table(table)
    op.drop_constraint("ck_api_keys_integration_source", "api_keys", type_="check")
    op.drop_column("api_keys", "integration_source")
