"""Bound the lifetime of private catalog AI previews."""

from sqlalchemy import text

from ..db import session_scope


def set_author(session, user_id: int) -> None:
    session.execute(text("SELECT set_config('app.catalog_ai_author', :author, true)"), {"author": str(user_id)})


def cleanup_expired_drafts(session, tenant_id: str) -> int:
    session.execute(text("SELECT set_config('app.catalog_ai_cleanup', '1', true)"))
    result = session.execute(text("""
        DELETE FROM catalog_ai_drafts
        WHERE tenant_id = :tenant AND id IN (
            SELECT id FROM catalog_ai_drafts
            WHERE tenant_id = :tenant AND expires_at <= clock_timestamp()
            ORDER BY expires_at, id LIMIT 100
        )
    """), {"tenant": tenant_id})
    return result.rowcount


def cleanup_catalog_ai_once() -> None:
    with session_scope(tenant_id="") as session:
        tenants = session.scalars(text("SELECT id FROM tenants ORDER BY id")).all()
    for tenant_id in tenants:
        with session_scope(tenant_id=tenant_id) as session:
            cleanup_expired_drafts(session, tenant_id)
