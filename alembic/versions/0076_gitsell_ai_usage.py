"""Separate model token usage, GitSell credits and known cost."""

import sqlalchemy as sa
from alembic import op

revision = "0076_gitsell_ai_usage"
down_revision = "0075_seller_sync_retries"
branch_labels = None
depends_on = None

TABLE = "ai_usage_events"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("gitsell_credits", sa.BigInteger()))
    op.add_column(TABLE, sa.Column("gitsell_microrubles_per_credit", sa.BigInteger()))
    # Older binaries leave this marker NULL. Classify their rows when reading,
    # so both historical events and writes after an image rollback follow the same rule.
    op.add_column(TABLE, sa.Column("cost_known", sa.Boolean()))

    op.create_check_constraint(
        "ck_ai_usage_gitsell_amounts", TABLE,
        "(gitsell_credits IS NULL OR gitsell_credits >= 0) AND "
        "(gitsell_microrubles_per_credit IS NULL OR gitsell_microrubles_per_credit > 0)",
    )
    op.create_check_constraint(
        "ck_ai_usage_cost_known", TABLE,
        "cost_known IS DISTINCT FROM false OR cost_microrubles = 0",
    )
    op.create_check_constraint(
        "ck_ai_usage_gitsell_reservation", TABLE,
        "(reserved_tokens IS NULL AND cost_known IS DISTINCT FROM false "
        "AND gitsell_credits IS NULL AND gitsell_microrubles_per_credit IS NULL) OR "
        "(reserved_tokens IS NOT NULL AND reserved_tokens > 0 AND (settled_at IS NOT NULL OR "
        "(gitsell_credits IS NULL AND cost_known IS NULL)))",
    )


def downgrade() -> None:
    op.drop_constraint("ck_ai_usage_gitsell_reservation", TABLE, type_="check")
    op.drop_constraint("ck_ai_usage_cost_known", TABLE, type_="check")
    op.drop_constraint("ck_ai_usage_gitsell_amounts", TABLE, type_="check")
    op.drop_column(TABLE, "cost_known")
    op.drop_column(TABLE, "gitsell_microrubles_per_credit")
    op.drop_column(TABLE, "gitsell_credits")
