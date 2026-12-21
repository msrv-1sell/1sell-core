"""Keep ownership revision allocation private to the migration role."""

from alembic import op

revision = "0090_owner_sequence_acl"
down_revision = "0089_saas_extension_enrollments"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        DO $$
        DECLARE
            grantee_id oid;
        BEGIN
            FOR grantee_id IN
                SELECT DISTINCT acl.grantee
                FROM pg_catalog.pg_class AS relation
                CROSS JOIN LATERAL pg_catalog.aclexplode(
                    coalesce(relation.relacl, pg_catalog.acldefault('s', relation.relowner))
                ) AS acl
                WHERE relation.oid = 'public.saas_connector_owner_revision_seq'::regclass
                  AND acl.grantee <> relation.relowner
                  AND acl.privilege_type IN ('USAGE', 'UPDATE')
            LOOP
                EXECUTE pg_catalog.format(
                    'REVOKE USAGE, UPDATE ON SEQUENCE public.saas_connector_owner_revision_seq FROM %s RESTRICT',
                    CASE WHEN grantee_id = 0 THEN 'PUBLIC'
                         ELSE pg_catalog.quote_ident(pg_catalog.pg_get_userbyid(grantee_id)) END
                );
            END LOOP;
        END
        $$;
    """)


def downgrade():
    # Older application code also uses the SECURITY DEFINER trigger. Do not restore excess access.
    pass
