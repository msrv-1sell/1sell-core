"""Persist neutral warehouse packaging and shipment target keys."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0099_checkout_logistics"
down_revision = "0098_checkout_adapters"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("checkout_packaging_rules",
                    sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="RESTRICT"), primary_key=True),
                    sa.Column("version", sa.Uuid(), nullable=False), sa.Column("contents", JSONB, nullable=False))
    op.execute("ALTER TABLE checkout_packaging_rules ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE checkout_packaging_rules FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY checkout_packaging_tenant ON checkout_packaging_rules
        USING (tenant_id=NULLIF(current_setting('app.tenant_id', true),''))
        WITH CHECK (tenant_id=NULLIF(current_setting('app.tenant_id', true),''))
    """)
    op.add_column("checkout_adapter_operations", sa.Column("target", sa.Text(), server_default="", nullable=False))
    op.drop_constraint("checkout_adapter_operations_tenant_id_kind_order_id_key", "checkout_adapter_operations", type_="unique")
    op.create_unique_constraint("uq_checkout_adapter_target", "checkout_adapter_operations", ["tenant_id", "kind", "order_id", "target"])


def downgrade():
    op.execute("ALTER TABLE checkout_packaging_rules NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE checkout_adapter_operations NO FORCE ROW LEVEL SECURITY")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM checkout_packaging_rules) OR EXISTS (SELECT FROM checkout_adapter_operations WHERE target<>'') THEN
                RAISE EXCEPTION 'checkout_logistics_history_required';
            END IF;
        END $$
    """)
    op.drop_constraint("uq_checkout_adapter_target", "checkout_adapter_operations", type_="unique")
    op.create_unique_constraint("checkout_adapter_operations_tenant_id_kind_order_id_key", "checkout_adapter_operations",
                                ["tenant_id", "kind", "order_id"])
    op.drop_column("checkout_adapter_operations", "target")
    op.execute("ALTER TABLE checkout_adapter_operations FORCE ROW LEVEL SECURITY")
    op.drop_table("checkout_packaging_rules")
