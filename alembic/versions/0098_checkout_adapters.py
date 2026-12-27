"""Add neutral checkout profile and operation history without rewriting old rows."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0098_checkout_adapters"
down_revision = "0094_unf_stock_reconciliation"
branch_labels = None
depends_on = None

TABLES = ("checkout_adapter_profiles", "checkout_adapter_quotes", "checkout_adapter_operations")


def tenant_column():
    return sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False)


def created_column():
    return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()"))


def upgrade():
    op.create_table(
        TABLES[0],
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True), tenant_column(),
        sa.Column("profile_id", sa.Uuid(), nullable=False), sa.Column("version", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False), sa.Column("adapter_id", sa.Text(), nullable=False),
        sa.Column("adapter_version", sa.Text(), nullable=False), sa.Column("country", sa.String(2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False), sa.Column("settings", JSONB, nullable=False),
        sa.Column("secrets", sa.LargeBinary(), nullable=False), sa.Column("disabled", sa.Boolean(), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=False), created_column(),
        sa.UniqueConstraint("tenant_id", "profile_id", "version"),
        sa.CheckConstraint("kind IN ('payment','shipping')"),
        sa.CheckConstraint("adapter_id ~ '^[a-z][a-z0-9-]{0,62}$'"),
    )
    op.create_index("ix_checkout_adapter_profile_latest", TABLES[0], ["tenant_id", "profile_id", "id"])
    op.create_table(
        TABLES[1],
        sa.Column("id", sa.Uuid(), primary_key=True), tenant_column(),
        sa.Column("profile_id", sa.Uuid(), nullable=False), sa.Column("profile_version", sa.Uuid(), nullable=False),
        sa.Column("method_id", sa.Text(), nullable=False), sa.Column("terms_version", sa.Text(), nullable=False),
        sa.Column("cart", JSONB, nullable=False), sa.Column("snapshot", JSONB, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("order_id", sa.Text(), nullable=True), created_column(),
        sa.ForeignKeyConstraint(("tenant_id", "profile_id", "profile_version"),
                                (f"{TABLES[0]}.tenant_id", f"{TABLES[0]}.profile_id", f"{TABLES[0]}.version")),
        sa.UniqueConstraint("tenant_id", "order_id"),
    )
    op.create_table(
        TABLES[2],
        sa.Column("id", sa.Uuid(), primary_key=True), tenant_column(), sa.Column("order_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False), sa.Column("profile_id", sa.Uuid(), nullable=False),
        sa.Column("profile_version", sa.Uuid(), nullable=False), sa.Column("method_id", sa.Text(), nullable=False),
        sa.Column("request", JSONB, nullable=False), sa.Column("result", JSONB, nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False), created_column(),
        sa.ForeignKeyConstraint(("tenant_id", "profile_id", "profile_version"),
                                (f"{TABLES[0]}.tenant_id", f"{TABLES[0]}.profile_id", f"{TABLES[0]}.version")),
        sa.UniqueConstraint("tenant_id", "kind", "order_id"),
        sa.CheckConstraint("kind IN ('payment','shipping')"),
    )
    scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY {table}_tenant ON {table} USING ({scope}) WITH CHECK ({scope})")


def downgrade():
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            DO $$ BEGIN
                IF EXISTS (SELECT FROM {table}) THEN
                    RAISE EXCEPTION 'checkout_adapter_history_required';
                END IF;
            END $$;
        """)
    for table in reversed(TABLES):
        op.drop_table(table)
