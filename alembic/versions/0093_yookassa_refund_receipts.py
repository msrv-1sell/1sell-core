"""Preserve private item allocations for test refunds with receipts."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0093_yookassa_refund_receipts"
down_revision = "0092_studio_peer_denials"
branch_labels = None
depends_on = None

TABLE = "yookassa_refund_receipts"


def upgrade():
    op.add_column(
        "yookassa_payment_receipts", sa.Column("receipt_disabled", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.execute("""
        CREATE FUNCTION protect_yookassa_payment_receipt() RETURNS trigger LANGUAGE plpgsql
        SET search_path = pg_catalog AS $$
        BEGIN
            IF OLD.receipt IS DISTINCT FROM NEW.receipt OR OLD.receipt_disabled IS DISTINCT FROM NEW.receipt_disabled THEN
                RAISE EXCEPTION 'yookassa_payment_receipt_is_immutable';
            END IF;
            RETURN NEW;
        END
        $$;
        CREATE TRIGGER protect_yookassa_payment_receipt
        BEFORE UPDATE OF receipt, receipt_disabled ON yookassa_payment_receipts
        FOR EACH ROW EXECUTE FUNCTION protect_yookassa_payment_receipt();
    """)
    op.create_table(
        TABLE,
        sa.Column("refund_id", sa.String(64), sa.ForeignKey("payment_refunds.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("owner_revision", sa.BigInteger(), nullable=False),
        sa.Column("lines", JSONB(), nullable=False),
        sa.CheckConstraint("owner_revision > 0"),
        sa.CheckConstraint("jsonb_typeof(lines) = 'array' AND jsonb_array_length(lines) BETWEEN 1 AND 80"),
    )
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    scope = f"""
        tenant_id = current_setting('app.tenant_id', true)
        AND EXISTS (
            SELECT FROM payment_refunds r JOIN payments p ON p.id = r.payment_id
            WHERE r.id = {TABLE}.refund_id AND p.tenant_id = {TABLE}.tenant_id
        )
    """
    op.execute(f"CREATE POLICY refund_receipt_read ON {TABLE} FOR SELECT USING ({scope})")
    op.execute(f"CREATE POLICY refund_receipt_insert ON {TABLE} FOR INSERT WITH CHECK ({scope})")


def downgrade():
    op.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE yookassa_payment_receipts NO FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM {TABLE}) THEN
                RAISE EXCEPTION 'yookassa_refund_receipt_history_required';
            END IF;
            IF EXISTS (SELECT FROM yookassa_payment_receipts WHERE receipt_disabled) THEN
                RAISE EXCEPTION 'yookassa_payment_receipt_mode_history_required';
            END IF;
        END $$;
    """)
    op.drop_table(TABLE)
    op.execute("DROP TRIGGER protect_yookassa_payment_receipt ON yookassa_payment_receipts")
    op.execute("DROP FUNCTION protect_yookassa_payment_receipt()")
    op.drop_column("yookassa_payment_receipts", "receipt_disabled")
    op.execute("ALTER TABLE yookassa_payment_receipts FORCE ROW LEVEL SECURITY")
