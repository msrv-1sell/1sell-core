"""Persist private catalog draft previews and published gallery alt text."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0083_catalog_ai_drafts"
down_revision = "0082_saas_tariff_packs"
branch_labels = None
depends_on = None

TABLE = "catalog_ai_drafts"


def upgrade() -> None:
    op.add_column("products", sa.Column("gallery_alts", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")))
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("author_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("external_id", sa.Text(), nullable=False),
        sa.Column("product_id", sa.Text(), nullable=False),
        sa.Column("product_version", sa.String(64), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("action", sa.String(8), nullable=False),
        sa.Column("photo_id", sa.String(64)),
        sa.Column("photo_hash", sa.String(64)),
        sa.Column("state", sa.String(12), nullable=False, server_default="pending"),
        sa.Column("error_code", sa.String(48)),
        sa.Column("result", JSONB),
        sa.Column("image", sa.LargeBinary()),
        sa.Column("apply_hash", sa.String(64)),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("clock_timestamp() + interval '24 hours'")),
        sa.Column("recover_after", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("clock_timestamp() + interval '2 minutes'")),
        sa.CheckConstraint("action IN ('content','analyze','edit','generate')"),
        sa.CheckConstraint("state IN ('pending','ready','failed','recoverable')"),
        sa.CheckConstraint("(result IS NOT NULL) = (state = 'ready')"),
        sa.CheckConstraint("image IS NULL OR (state = 'ready' AND octet_length(image) BETWEEN 1 AND 921600)"),
        sa.CheckConstraint("apply_hash IS NULL OR state = 'ready'"),
        sa.CheckConstraint("(photo_id IS NULL) = (photo_hash IS NULL)"),
    )
    op.create_index("ix_catalog_ai_drafts_expiry", TABLE, ["tenant_id", "expires_at", "id"])
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    tenant = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
    author = f"{tenant} AND author_id::text = current_setting('app.catalog_ai_author', true)"
    maintenance = (f"{tenant} AND expires_at <= clock_timestamp() "
                   "AND current_setting('app.catalog_ai_cleanup', true) = '1'")
    op.execute(f"CREATE POLICY author_access ON {TABLE} USING ({author}) WITH CHECK ({author})")
    op.execute(f"CREATE POLICY expired_read ON {TABLE} FOR SELECT USING ({maintenance})")
    op.execute(f"CREATE POLICY expired_delete ON {TABLE} FOR DELETE USING ({maintenance})")


def downgrade() -> None:
    for table in (TABLE, "products"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM {TABLE}) OR EXISTS (SELECT FROM products WHERE gallery_alts <> '{{}}'::jsonb) THEN
                RAISE EXCEPTION 'catalog_ai_draft_or_alt_history_required';
            END IF;
        END $$
    """)
    op.drop_table(TABLE)
    op.drop_column("products", "gallery_alts")
    op.execute("ALTER TABLE products FORCE ROW LEVEL SECURITY")
