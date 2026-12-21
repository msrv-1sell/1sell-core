"""Track shop ownership revisions independently of seller sessions."""

import sqlalchemy as sa
from alembic import op


revision = "0087_saas_owner_revision"
down_revision = "0086_on_prem_manual_payments"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "saas_connector_owner_revisions",
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("revision > 0"),
    )
    op.execute("CREATE SEQUENCE public.saas_connector_owner_revision_seq AS bigint NO CYCLE")

    # Freeze membership writes until the backfill and trigger are both installed.
    op.execute("ALTER TABLE public.seller_memberships NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute("""
        INSERT INTO public.saas_connector_owner_revisions (tenant_id, revision)
        SELECT tenant_id, nextval('public.saas_connector_owner_revision_seq'::regclass)
        FROM public.seller_memberships
        WHERE role = 'owner' AND revoked_at IS NULL
    """)
    op.execute("ALTER TABLE public.seller_memberships FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = on")

    op.execute("""
        ALTER TABLE public.saas_connector_owner_revisions ENABLE ROW LEVEL SECURITY;
        ALTER TABLE public.saas_connector_owner_revisions FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_read ON public.saas_connector_owner_revisions FOR SELECT
            USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''));
        CREATE POLICY revision_maintainer ON public.saas_connector_owner_revisions TO CURRENT_USER
            USING (true) WITH CHECK (true);
    """)
    op.execute("""
        CREATE FUNCTION public.record_saas_connector_owner_change() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog SET row_security = on AS $$
        DECLARE
            previous_tenant text;
            current_tenant text;
            affected_tenant text;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                IF OLD.role = 'owner' AND OLD.revoked_at IS NULL THEN
                    previous_tenant := OLD.tenant_id;
                END IF;
            END IF;
            IF TG_OP <> 'DELETE' THEN
                IF NEW.role = 'owner' AND NEW.revoked_at IS NULL THEN
                    current_tenant := NEW.tenant_id;
                END IF;
            END IF;

            IF previous_tenant IS NOT NULL AND previous_tenant = current_tenant THEN
                IF OLD.user_id = NEW.user_id THEN
                    RETURN NULL;
                END IF;
            END IF;

            FOR affected_tenant IN
                SELECT DISTINCT tenant_id
                FROM pg_catalog.unnest(ARRAY[previous_tenant, current_tenant]) AS scope(tenant_id)
                WHERE tenant_id IS NOT NULL
                ORDER BY tenant_id
            LOOP
                -- A cascade can remove the tenant before its membership delete trigger runs.
                INSERT INTO public.saas_connector_owner_revisions (tenant_id, revision)
                SELECT id, pg_catalog.nextval('public.saas_connector_owner_revision_seq'::regclass)
                FROM public.tenants WHERE id = affected_tenant
                ON CONFLICT (tenant_id) DO UPDATE SET
                    revision = pg_catalog.nextval('public.saas_connector_owner_revision_seq'::regclass);
            END LOOP;
            RETURN NULL;
        END;
        $$;
        REVOKE ALL ON FUNCTION public.record_saas_connector_owner_change() FROM PUBLIC;
        CREATE TRIGGER saas_connector_owner_changed
            AFTER INSERT OR UPDATE OF tenant_id, user_id, role, revoked_at OR DELETE
            ON public.seller_memberships
            FOR EACH ROW EXECUTE FUNCTION public.record_saas_connector_owner_change();
    """)


def downgrade():
    op.execute("LOCK TABLE public.seller_memberships IN SHARE ROW EXCLUSIVE MODE")
    # The sequence retains the allocation marker even if the last tracked shop is deleted.
    op.execute("""
        DO $$ BEGIN
            IF (SELECT is_called FROM public.saas_connector_owner_revision_seq) THEN
                RAISE EXCEPTION 'saas_connector_owner_revision_history_required';
            END IF;
        END $$;
    """)
    op.execute("DROP TRIGGER saas_connector_owner_changed ON public.seller_memberships")
    op.execute("DROP FUNCTION public.record_saas_connector_owner_change()")
    op.drop_table("saas_connector_owner_revisions")
    op.execute("DROP SEQUENCE public.saas_connector_owner_revision_seq")
