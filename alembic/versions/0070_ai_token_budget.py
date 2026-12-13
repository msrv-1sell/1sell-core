"""Track model-call reservations and their settlement in the AI ledger."""

import sqlalchemy as sa
from alembic import op

revision = "0070_ai_token_budget"
down_revision = "0069_saas_self_service"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ai_usage_events", sa.Column("reserved_tokens", sa.BigInteger()))
    op.add_column("ai_usage_events", sa.Column("settled_at", sa.DateTime(timezone=True)))
    op.create_check_constraint(
        "ck_ai_usage_reservation", "ai_usage_events",
        "(reserved_tokens IS NULL AND settled_at IS NULL) OR "
        "(reserved_tokens IS NOT NULL AND reserved_tokens > 0 AND "
        "(settled_at IS NOT NULL OR (tokens = 0 AND cost_microrubles = 0)))",
    )


def downgrade() -> None:
    op.drop_constraint("ck_ai_usage_reservation", "ai_usage_events", type_="check")
    op.drop_column("ai_usage_events", "settled_at")
    op.drop_column("ai_usage_events", "reserved_tokens")
