"""Persist SaaS connector assignments and terminal, per-assignment revocations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "0088_saas_connector_assignments"
down_revision = "0087_saas_owner_revision"
branch_labels = None
depends_on = None

ASSIGNMENTS = "saas_connector_assignments"
REVOCATIONS = "saas_connector_assignment_revocations"


def upgrade():
    op.create_table(
        ASSIGNMENTS,
        sa.Column("assignment_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("product_id", sa.String(64), nullable=False),
        sa.Column("owner_revision", sa.BigInteger(), nullable=False),
        sa.Column("purchase_ref", sa.String(128), nullable=False),
        sa.UniqueConstraint("tenant_id", "assignment_id"),
        sa.UniqueConstraint("tenant_id", "purchase_ref", "owner_revision", name="uq_saas_assignment_purchase_revision"),
        sa.CheckConstraint("owner_revision > 0"),
        sa.CheckConstraint("purchase_ref ~ '^[A-Za-z0-9][A-Za-z0-9._:-]*$'"),
    )
    op.create_table(
        REVOCATIONS,
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("assignment_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.ForeignKeyConstraint(
            ["tenant_id", "assignment_id"], [f"{ASSIGNMENTS}.tenant_id", f"{ASSIGNMENTS}.assignment_id"],
            ondelete="RESTRICT",
        ),
    )
    scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
    for table in (ASSIGNMENTS, REVOCATIONS):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY tenant_read ON {table} FOR SELECT USING ({scope})")
        op.execute(f"CREATE POLICY tenant_append ON {table} FOR INSERT WITH CHECK ({scope})")


def downgrade():
    # Block DML until the migration owner can inspect all scopes and finish the rollback.
    for table in (ASSIGNMENTS, REVOCATIONS):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM {ASSIGNMENTS}) OR EXISTS (SELECT FROM {REVOCATIONS}) THEN
                RAISE EXCEPTION 'saas_connector_assignment_history_required';
            END IF;
        END $$;
    """)
    op.drop_table(REVOCATIONS)
    op.drop_table(ASSIGNMENTS)
