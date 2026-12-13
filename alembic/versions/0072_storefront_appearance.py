"""Keep editable storefront drafts and immutable publication history."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0072_storefront_appearance"
down_revision = "0071_seller_agent_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "storefront_appearance_publications",
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("version", sa.Uuid(), primary_key=True),
        sa.Column("settings", JSONB, nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("published_by", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="SET NULL")),
    )
    op.create_index("ix_storefront_appearance_history", "storefront_appearance_publications", ["tenant_id", "published_at"])
    op.create_table(
        "storefront_appearance",
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("draft_version", sa.Uuid()),
        sa.Column("draft", JSONB),
        sa.Column("published_version", sa.Uuid()),
        sa.CheckConstraint("(draft IS NULL) = (draft_version IS NULL)", name="ck_storefront_appearance_draft"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "published_version"],
            ["storefront_appearance_publications.tenant_id", "storefront_appearance_publications.version"],
            name="fk_storefront_appearance_published", deferrable=True, initially="DEFERRED",
        ),
    )
    for table in ("storefront_appearance", "storefront_appearance_publications"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        predicate = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
        op.execute(f"CREATE POLICY store_isolation ON {table} USING ({predicate}) WITH CHECK ({predicate})")


def downgrade() -> None:
    op.drop_table("storefront_appearance")
    op.drop_table("storefront_appearance_publications")
