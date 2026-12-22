"""Preserve an authenticated release verifier denial across transport outages."""

import sqlalchemy as sa
from alembic import op

revision = "0092_studio_peer_denials"
down_revision = "0091_studio_designs"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("storefront_studio_decisions", sa.Column("peer_denied_at", sa.DateTime(timezone=True)))


def downgrade():
    op.execute("ALTER TABLE storefront_studio_decisions NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM storefront_studio_decisions WHERE peer_denied_at IS NOT NULL) THEN
                RAISE EXCEPTION 'storefront_studio_peer_denial_history_required';
            END IF;
        END $$;
    """)
    op.execute("ALTER TABLE storefront_studio_decisions FORCE ROW LEVEL SECURITY")
    op.drop_column("storefront_studio_decisions", "peer_denied_at")
