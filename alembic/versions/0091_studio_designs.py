"""Keep private Studio drafts and versioned public design snapshots."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0091_studio_designs"
down_revision = "0090_owner_sequence_acl"
branch_labels = None
depends_on = None

DRAFTS = "storefront_studio_drafts"
PUBLICATIONS = "storefront_studio_designs"
ASSIGNMENTS = "storefront_studio_assignments"
DECISIONS = "storefront_studio_decisions"


def upgrade():
    op.create_table(
        ASSIGNMENTS,
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("assignment_id", sa.Uuid(), primary_key=True),
        sa.Column("owner_revision", sa.BigInteger(), nullable=False),
        sa.Column("session_id", sa.BigInteger(), nullable=False),
        sa.Column("request", JSONB, nullable=False),
        sa.Column("registered", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("owner_revision > 0 AND session_id > 0"),
        sa.CheckConstraint("jsonb_typeof(request) = 'object'"),
    )
    op.create_index("ix_studio_assignment_owner", ASSIGNMENTS, ["tenant_id", "owner_revision", "confirmed_at"])
    op.create_table(
        DECISIONS,
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("assignment_id", sa.Uuid(), primary_key=True),
        sa.Column("release_id", sa.BigInteger(), primary_key=True),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("document", sa.Text(), nullable=False),
        sa.CheckConstraint("release_id > 0 AND sequence > 0"),
        sa.CheckConstraint("octet_length(document) BETWEEN 1 AND 16384"),
        sa.ForeignKeyConstraint(["tenant_id", "assignment_id"], [f"{ASSIGNMENTS}.tenant_id", f"{ASSIGNMENTS}.assignment_id"]),
    )
    op.create_table(
        DRAFTS,
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("version", sa.Uuid(), nullable=False),
        sa.Column("design", JSONB, nullable=False),
        sa.CheckConstraint("jsonb_typeof(design) = 'object'"),
    )
    op.create_table(
        PUBLICATIONS,
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("version", sa.Uuid(), primary_key=True),
        sa.Column("design", JSONB, nullable=False),
        sa.Column("release_sha256", sa.String(64), nullable=False),
        sa.Column("assignment_id", sa.Uuid(), nullable=False),
        sa.Column("release_id", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("jsonb_typeof(design) = 'object'"),
        sa.CheckConstraint("release_sha256 ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("release_id > 0"),
        sa.ForeignKeyConstraint(["tenant_id", "assignment_id"], [f"{ASSIGNMENTS}.tenant_id", f"{ASSIGNMENTS}.assignment_id"]),
        sa.ForeignKeyConstraint(
            ["tenant_id", "version"],
            ["storefront_appearance_publications.tenant_id", "storefront_appearance_publications.version"],
            ondelete="CASCADE",
        ),
    )
    scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
    for table in (DRAFTS, PUBLICATIONS, ASSIGNMENTS, DECISIONS):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY studio_draft_scope ON {DRAFTS} USING ({scope}) WITH CHECK ({scope})")
    op.execute(f"CREATE POLICY studio_design_read ON {PUBLICATIONS} FOR SELECT USING ({scope})")
    op.execute(f"CREATE POLICY studio_design_append ON {PUBLICATIONS} FOR INSERT WITH CHECK ({scope})")
    for table in (ASSIGNMENTS, DECISIONS):
        op.execute(f"CREATE POLICY studio_read ON {table} FOR SELECT USING ({scope})")
        op.execute(f"CREATE POLICY studio_insert ON {table} FOR INSERT WITH CHECK ({scope})")
        op.execute(f"CREATE POLICY studio_update ON {table} FOR UPDATE USING ({scope}) WITH CHECK ({scope})")


def downgrade():
    tables = (PUBLICATIONS, DRAFTS, DECISIONS, ASSIGNMENTS)
    for table in tables:
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM {DRAFTS}) OR EXISTS (SELECT FROM {ASSIGNMENTS}) THEN
                RAISE EXCEPTION 'storefront_studio_design_history_required';
            END IF;
        END $$;
    """)
    for table in tables:
        op.drop_table(table)
