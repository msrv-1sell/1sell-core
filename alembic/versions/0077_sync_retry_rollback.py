"""Keep retry authority out of the arrays read and written by Core 0072."""

import sqlalchemy as sa
from alembic import op

revision = "0077_sync_retry_rollback"
down_revision = "0076_gitsell_ai_usage"
branch_labels = None
depends_on = None

FLAGS = (
    ("seller_agent_access", "sync_retry_enabled"),
    ("seller_mcp_grants", "sync_retry_granted"),
)


def upgrade() -> None:
    for table, flag in FLAGS:
        op.add_column(table, sa.Column(flag, sa.Boolean(), nullable=False, server_default=sa.false()))
        # Alembic runs as the table owner on the pilot. Its DDL locks cover the backfill.
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            UPDATE {table}
            SET {flag} = coalesce('sync' = ANY(blocks), false),
                blocks = array_remove(blocks, 'sync_retry')
            WHERE 'sync_retry' = ANY(blocks)
        """)
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.create_check_constraint(
            f"ck_{table}_sync_retry_scope", table,
            f"array_position(blocks, 'sync_retry') IS NULL AND (NOT {flag} OR array_position(blocks, 'sync') IS NOT NULL)",
        )

    op.execute("""
        CREATE FUNCTION seller_retry_legacy_settings() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
        BEGIN
            -- 0072 replaces the whole visible policy, without the new opt-in.
            IF current_setting('app.seller_retry_explicit_settings', true) IS DISTINCT FROM 'on' THEN
                NEW.sync_retry_enabled := false;
                IF OLD.sync_retry_enabled THEN
                    UPDATE public.seller_sync_retries
                    SET state = CASE WHEN expires_at <= statement_timestamp() THEN 'expired' ELSE 'stale' END,
                        decided_at = statement_timestamp(),
                        decided_by = coalesce((
                            SELECT user_id FROM public.seller_memberships
                            WHERE tenant_id = OLD.tenant_id AND role = 'owner' AND revoked_at IS NULL
                        ), 0)
                    WHERE tenant_id = OLD.tenant_id AND state = 'pending';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER seller_retry_legacy_settings
            BEFORE UPDATE OF blocks ON seller_agent_access
            FOR EACH ROW EXECUTE FUNCTION seller_retry_legacy_settings();
    """)
    op.execute("""
        CREATE FUNCTION seller_retry_changed_grant() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
        BEGIN
            NEW.sync_retry_granted := false;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER seller_retry_changed_grant
            BEFORE UPDATE OF blocks, subject_user_id ON seller_mcp_grants
            FOR EACH ROW WHEN (OLD.blocks IS DISTINCT FROM NEW.blocks
                               OR OLD.subject_user_id IS DISTINCT FROM NEW.subject_user_id)
            EXECUTE FUNCTION seller_retry_changed_grant();
    """)
    op.execute("""
        CREATE FUNCTION seller_retry_lost_owner() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF NEW.role = 'owner' AND NEW.revoked_at IS NULL AND NEW.user_id = OLD.user_id THEN
                    RETURN NULL;
                END IF;
            END IF;
            UPDATE public.seller_mcp_grants SET sync_retry_granted = false
            WHERE tenant_id = OLD.tenant_id AND subject_user_id = OLD.user_id
              AND sync_retry_granted AND revoked_at IS NULL;
            -- 0 marks a database invalidation. A membership write has no confirming user.
            UPDATE public.seller_sync_retries
            SET state = CASE WHEN expires_at <= statement_timestamp() THEN 'expired' ELSE 'stale' END,
                decided_at = statement_timestamp(), decided_by = 0
            WHERE tenant_id = OLD.tenant_id AND created_by = OLD.user_id AND state = 'pending';
            RETURN NULL;
        END;
        $$;
        CREATE TRIGGER seller_retry_lost_owner
            AFTER UPDATE OF role, revoked_at, user_id OR DELETE ON seller_memberships
            FOR EACH ROW WHEN (OLD.role = 'owner' AND OLD.revoked_at IS NULL)
            EXECUTE FUNCTION seller_retry_lost_owner();
    """)


def downgrade() -> None:
    for table, trigger in (
        ("seller_memberships", "seller_retry_lost_owner"),
        ("seller_mcp_grants", "seller_retry_changed_grant"),
        ("seller_agent_access", "seller_retry_legacy_settings"),
    ):
        op.execute(f"DROP TRIGGER {trigger} ON {table}")
        op.execute(f"DROP FUNCTION {trigger}()")
    for table, flag in FLAGS:
        op.drop_constraint(f"ck_{table}_sync_retry_scope", table, type_="check")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"UPDATE {table} SET blocks = array_append(blocks, 'sync_retry') WHERE {flag}")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.drop_column(table, flag)
