"""Preserve existing Free limits and add an isolated AI package ledger."""

import sqlalchemy as sa
from alembic import op

revision = "0082_saas_tariff_packs"
down_revision = "0081_storefront_templates"
branch_labels = None
depends_on = None

PACKS = "ai_pack_invoices"
BANK = "hosting_bank_receipts"
EVENTS = "ai_usage_events"


def upgrade() -> None:
    # The first default freezes existing shops. Only later inserts get the new limits.
    op.add_column("tenants", sa.Column("legacy_free_limits", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.alter_column("tenants", "legacy_free_limits", server_default=sa.false())
    op.create_table(
        PACKS,
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("external_number", sa.String(128), nullable=False),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("tokens", sa.BigInteger(), nullable=False),
        sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("paid_at", sa.DateTime(timezone=True)),
        sa.Column("bank_operation_id", sa.String(128)),
        sa.UniqueConstraint("tenant_id", "request_id"),
        sa.UniqueConstraint("tenant_id", "external_number"),
        sa.CheckConstraint("tokens BETWEEN 1 AND 9007199254740991 AND amount_kopecks BETWEEN 1 AND 999999999999"),
        sa.CheckConstraint("(bank_operation_id IS NULL) = (paid_at IS NULL)"),
    )
    op.create_index("ix_ai_pack_invoices_history", PACKS, ["tenant_id", "created_at", "id"])
    op.create_table(
        BANK,
        sa.Column("bank_operation_id", sa.String(128), primary_key=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("invoice_id", sa.Uuid(), nullable=False),
        sa.Column("invoice_kind", sa.Text(), nullable=False),
        sa.CheckConstraint("invoice_kind IN ('hosting', 'ai_pack')"),
    )
    # The migration owner must also see subscriptions under FORCE RLS during backfill.
    op.execute("ALTER TABLE hosting_invoices NO FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        INSERT INTO {BANK} (bank_operation_id, tenant_id, invoice_id, invoice_kind)
        SELECT bank_operation_id, tenant_id, id, 'hosting'
        FROM hosting_invoices WHERE bank_operation_id IS NOT NULL
    """)
    op.execute("ALTER TABLE hosting_invoices FORCE ROW LEVEL SECURITY")
    for table in (PACKS, BANK):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
    op.execute(f"CREATE POLICY store_isolation ON {PACKS} USING ({scope}) WITH CHECK ({scope})")
    op.execute(f"CREATE POLICY store_receipt_read ON {BANK} FOR SELECT USING ({scope})")
    op.execute(f"CREATE POLICY store_receipt_claim ON {BANK} FOR INSERT WITH CHECK ({scope})")
    # Keep the cross-kind uniqueness rule even when the previous Core confirms a Pro invoice.
    op.execute(f"""
        CREATE FUNCTION claim_hosting_bank_operation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF OLD.bank_operation_id IS NOT DISTINCT FROM NEW.bank_operation_id THEN
                    RETURN NEW;
                END IF;
                IF OLD.bank_operation_id IS NOT NULL THEN
                    RAISE EXCEPTION 'a paid invoice cannot change its bank operation' USING ERRCODE = '23514';
                END IF;
            END IF;
            IF NEW.bank_operation_id IS NOT NULL THEN
                INSERT INTO {BANK} (bank_operation_id, tenant_id, invoice_id, invoice_kind)
                VALUES (NEW.bank_operation_id, NEW.tenant_id, NEW.id, TG_ARGV[0])
                ON CONFLICT (bank_operation_id) DO NOTHING;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'bank operation already recorded' USING
                        ERRCODE = '23505', CONSTRAINT = 'uq_hosting_invoice_bank_operation';
                END IF;
            END IF;
            RETURN NEW;
        END $$
    """)
    for table, kind in (("hosting_invoices", "hosting"), (PACKS, "ai_pack")):
        op.execute(f"""
            CREATE TRIGGER claim_bank_operation BEFORE INSERT OR UPDATE OF bank_operation_id ON {table}
            FOR EACH ROW EXECUTE FUNCTION claim_hosting_bank_operation('{kind}')
        """)

    op.add_column(EVENTS, sa.Column("included_limit_at_reservation", sa.BigInteger()))
    op.add_column(EVENTS, sa.Column("pack_reserved_tokens", sa.BigInteger(), nullable=False, server_default="0"))
    op.add_column(EVENTS, sa.Column("pack_consumed_tokens", sa.BigInteger()))
    op.create_check_constraint(
        "ck_ai_usage_pack_allocation", EVENTS,
        "(included_limit_at_reservation IS NULL AND pack_reserved_tokens = 0 AND pack_consumed_tokens IS NULL) OR "
        "(included_limit_at_reservation IS NOT NULL AND included_limit_at_reservation > 0 "
        "AND reserved_tokens IS NOT NULL AND pack_reserved_tokens BETWEEN 0 AND reserved_tokens "
        "AND ((settled_at IS NULL AND pack_consumed_tokens IS NULL) OR "
        "(settled_at IS NOT NULL AND pack_consumed_tokens IS NOT NULL AND pack_consumed_tokens >= 0 "
        "AND pack_consumed_tokens <= least(tokens, reserved_tokens))))",
    )
    op.create_index("ix_ai_usage_pack_balance", EVENTS, ["tenant_id"], postgresql_where=sa.text(
        "(settled_at IS NULL AND pack_reserved_tokens > 0) OR pack_consumed_tokens > 0",
    ))


def downgrade() -> None:
    # The old schema cannot represent paid token balances, open pack holds or invoice history.
    op.execute(f"ALTER TABLE {PACKS} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {BANK} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM tenants WHERE NOT legacy_free_limits) THEN
                RAISE EXCEPTION 'saas_tariff_cohort_required';
            END IF;
            IF EXISTS (SELECT FROM {PACKS}) OR EXISTS (SELECT FROM {BANK} WHERE invoice_kind = 'ai_pack') THEN
                RAISE EXCEPTION 'ai_package_history_required';
            END IF;
        END $$
    """)
    for table in (PACKS, "hosting_invoices"):
        op.execute(f"DROP TRIGGER claim_bank_operation ON {table}")
    op.execute("DROP FUNCTION claim_hosting_bank_operation()")
    op.drop_index("ix_ai_usage_pack_balance", table_name=EVENTS)
    op.drop_constraint("ck_ai_usage_pack_allocation", EVENTS, type_="check")
    for name in ("pack_consumed_tokens", "pack_reserved_tokens", "included_limit_at_reservation"):
        op.drop_column(EVENTS, name)
    op.drop_table(BANK)
    op.drop_table(PACKS)
    op.drop_column("tenants", "legacy_free_limits")
