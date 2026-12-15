"""Preserve the accepted admission snapshot for new self-service shops."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0084_seller_legal_receipts"
down_revision = "0083_catalog_ai_drafts"
branch_labels = None
depends_on = None

TABLE = "seller_legal_receipts"
CHALLENGES = "seller_legal_challenges"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("snapshot", JSONB, nullable=False),
        sa.Column("accept_offer", sa.Boolean(), nullable=False),
        sa.Column("accept_processing", sa.Boolean(), nullable=False),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_seller_legal_digest"),
        sa.CheckConstraint("jsonb_typeof(snapshot) = 'object'", name="ck_seller_legal_snapshot_object"),
        sa.CheckConstraint("accept_offer AND accept_processing", name="ck_seller_legal_confirmations"),
    )
    op.create_index("ix_seller_legal_receipts_user", TABLE, ["user_id"])
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    owner = f"""
        tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
        AND user_id::text = current_setting('app.seller_legal_user_id', true)
        AND EXISTS (
            SELECT 1 FROM seller_memberships m
            JOIN tenants t ON t.id = m.tenant_id
            JOIN users u ON u.id = m.user_id
            WHERE m.tenant_id = {TABLE}.tenant_id AND m.user_id = {TABLE}.user_id
                AND m.role = 'owner' AND m.revoked_at IS NULL AND u.is_confirmed AND t.enabled
                AND t.self_service_owner_id = {TABLE}.user_id
        )
    """
    op.execute(f"CREATE POLICY receipt_owner_read ON {TABLE} FOR SELECT USING ({owner})")
    op.execute(f"CREATE POLICY receipt_owner_insert ON {TABLE} FOR INSERT WITH CHECK ({owner})")

    op.create_table(
        CHALLENGES,
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("binding", sa.String(64), nullable=False),
        sa.Column("code_hash", sa.String(97), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts_left", sa.SmallInteger(), nullable=False),
        sa.CheckConstraint("attempts_left BETWEEN 0 AND 3", name="ck_seller_legal_challenge_attempts"),
    )
    op.execute(f"ALTER TABLE {CHALLENGES} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {CHALLENGES} FORCE ROW LEVEL SECURITY")
    actor = "user_id::text = current_setting('app.seller_legal_user_id', true)"
    op.execute(f"CREATE POLICY challenge_actor ON {CHALLENGES} USING ({actor}) WITH CHECK ({actor})")


def downgrade() -> None:
    op.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM {TABLE}) THEN
                RAISE EXCEPTION 'seller_legal_receipt_history_required';
            END IF;
        END $$
    """)
    op.drop_table(CHALLENGES)
    op.drop_table(TABLE)
