"""Persist seller proposals and confirmation outcomes for status reconciliation retries."""

import sqlalchemy as sa
from alembic import op

revision = "0075_seller_sync_retries"
down_revision = "0074_payment_discrepancies"
branch_labels = None
depends_on = None

TABLE = "seller_sync_retries"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("channel", sa.String(48), nullable=False),
        sa.Column("source_job_id", sa.Uuid(), nullable=False),
        sa.Column("source_digest", sa.String(64), nullable=False),
        sa.Column("window_since", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(8), nullable=False),
        sa.Column("created_by", sa.BigInteger(), nullable=False),
        sa.Column("grant_id", sa.Uuid()),
        sa.Column("state", sa.String(8), nullable=False, server_default="pending"),
        sa.Column("decided_by", sa.BigInteger()),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("queued_job_id", sa.Uuid()),
        sa.CheckConstraint("window_since < window_until AND created_at < expires_at", name="ck_sync_retry_times"),
        sa.CheckConstraint(
            "(source = 'cabinet' AND grant_id IS NULL) OR (source = 'mcp' AND grant_id IS NOT NULL)",
            name="ck_sync_retry_source",
        ),
        sa.CheckConstraint(
            "(state = 'pending' AND decided_by IS NULL AND decided_at IS NULL AND queued_job_id IS NULL) OR "
            "(state IN ('expired', 'stale', 'queued') AND decided_by IS NOT NULL AND decided_at IS NOT NULL "
            "AND ((state = 'queued') = (queued_job_id IS NOT NULL)))",
            name="ck_sync_retry_decision",
        ),
    )
    op.create_index("ix_seller_sync_retry_recent", TABLE, ["tenant_id", "created_at", "id"])
    op.create_index(
        "uq_seller_sync_retry_queued", TABLE, ["tenant_id", "channel", "source_job_id"],
        unique=True, postgresql_where=sa.text("state = 'queued'"),
    )
    op.create_index(
        "ix_connector_status_sync_recent", "connector_jobs", ["tenant_id", "channel", "created_at", "id"],
        postgresql_where=sa.text("job_type = 'pull_orders' AND payload->>'operation' = 'sync_statuses'"),
    )
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        CREATE POLICY store_isolation ON {TABLE}
        USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
        WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
    """)


def downgrade() -> None:
    op.drop_index("ix_connector_status_sync_recent", table_name="connector_jobs")
    op.drop_table(TABLE)
