"""Store hosted extension challenges and single-shop Studio purchase bindings."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0089_saas_extension_enrollments"
down_revision = "0088_saas_connector_assignments"
branch_labels = None
depends_on = None

ENROLLMENTS = "saas_extension_enrollments"
REGISTERED = "saas_extension_enrollment_registered"
STUDIO_SHOPS = "saas_studio_purchase_shops"


def upgrade():
    op.create_table(
        ENROLLMENTS,
        sa.Column("assignment_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("scope", postgresql.JSONB(), nullable=False),
        sa.Column("session_binding", sa.String(64), nullable=False),
        sa.UniqueConstraint("tenant_id", "assignment_id"),
        sa.CheckConstraint("session_binding ~ '^[0-9a-f]{64}$'"),
    )
    op.create_index("ix_saas_extension_enrollments_tenant", ENROLLMENTS, ["tenant_id"])
    op.create_table(
        REGISTERED,
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("assignment_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.ForeignKeyConstraint(
            ["tenant_id", "assignment_id"], [f"{ENROLLMENTS}.tenant_id", f"{ENROLLMENTS}.assignment_id"],
            ondelete="CASCADE",
        ),
    )
    op.create_table(
        STUDIO_SHOPS,
        sa.Column("purchase_ref", sa.String(128), primary_key=True),
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False),
    )
    scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
    for table in (ENROLLMENTS, REGISTERED, STUDIO_SHOPS):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY tenant_read ON {table} FOR SELECT USING ({scope})")
        op.execute(f"CREATE POLICY tenant_append ON {table} FOR INSERT WITH CHECK ({scope})")


def downgrade():
    for table in (ENROLLMENTS, REGISTERED, STUDIO_SHOPS):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM {ENROLLMENTS}) OR EXISTS (SELECT FROM {STUDIO_SHOPS}) THEN
                RAISE EXCEPTION 'saas_extension_enrollment_history_required';
            END IF;
        END $$;
    """)
    op.drop_table(STUDIO_SHOPS)
    op.drop_table(REGISTERED)
    op.drop_table(ENROLLMENTS)
