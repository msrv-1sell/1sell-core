"""Keep template selections by version outside the legacy appearance JSON."""

import sqlalchemy as sa
from alembic import op

revision = "0081_storefront_templates"
down_revision = "0080_cdek_shipments"
branch_labels = None
depends_on = None

TABLE = "storefront_appearance_templates"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("version", sa.Uuid(), primary_key=True),
        sa.Column("is_draft", sa.Boolean(), nullable=False),
        sa.Column("storefront_id", sa.Text(), nullable=False),
        sa.Column("storefront_version", sa.Text(), nullable=False),
        sa.CheckConstraint("storefront_id ~ '^[a-z][a-z0-9-]{2,63}$'", name="ck_appearance_template_id"),
        sa.CheckConstraint(
            "storefront_version ~ '^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)$'",
            name="ck_appearance_template_version",
        ),
    )
    op.create_index("uq_appearance_draft_template", TABLE, ["tenant_id"], unique=True,
                    postgresql_where=sa.text("is_draft"))
    scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY store_isolation ON {TABLE} USING ({scope}) WITH CHECK ({scope})")


def downgrade() -> None:
    op.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM {TABLE}) THEN
                RAISE EXCEPTION 'storefront_template_history_required';
            END IF;
        END $$
    """)
    op.drop_table(TABLE)
