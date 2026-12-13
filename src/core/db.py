from __future__ import annotations

import os
from contextlib import contextmanager
from .mw.tenant import get_tenant_id, integration_access_mode
from typing import Iterator

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine, URL
from sqlalchemy.orm import sessionmaker, Session


def build_database_url() -> URL:
    return URL.create(
        "postgresql+psycopg2",
        username=os.getenv("DB_USER", "appuser"),
        password=os.getenv("DB_PASSWORD", "apppassword"),
        host=os.getenv("DB_HOST", "pg"),
        port=int(os.getenv("DB_PORT", "5432")),
        database=os.getenv("DB_NAME", "appdb"),
    )


_engine = create_engine(
    build_database_url(),
    connect_args={"options": "-c timezone=UTC"},
    pool_pre_ping=True,
    future=True,
)
_SessionLocal = sessionmaker(bind=_engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True)


_RUNTIME_ROLE_CHECK = text("""
    WITH accessible_roles AS (
        SELECT oid, rolsuper, rolbypassrls
        FROM pg_catalog.pg_roles
        WHERE pg_catalog.pg_has_role(current_user, oid, 'MEMBER')
           OR pg_catalog.pg_has_role(session_user, oid, 'MEMBER')
    )
    SELECT
        EXISTS (SELECT FROM accessible_roles WHERE rolsuper) AS superuser,
        EXISTS (SELECT FROM accessible_roles WHERE rolbypassrls) AS bypassrls,
        EXISTS (
            SELECT
            FROM pg_catalog.pg_class AS tbl
            JOIN pg_catalog.pg_namespace AS ns ON ns.oid = tbl.relnamespace
            JOIN accessible_roles AS owner ON owner.oid = tbl.relowner
            WHERE tbl.relkind IN ('r', 'p')
              AND ns.nspname !~ '^pg_'
              AND ns.nspname <> 'information_schema'
        ) AS owns_tables
""")


def verify_runtime_role() -> None:
    try:
        with _engine.connect() as connection:
            superuser, bypassrls, owns_tables = connection.execute(_RUNTIME_ROLE_CHECK).one()
    except Exception:
        raise RuntimeError(
            "Core startup could not connect to PostgreSQL or verify the runtime role"
        ) from None

    if superuser:
        raise RuntimeError("Core PostgreSQL runtime role has access to SUPERUSER")
    if bypassrls:
        raise RuntimeError("Core PostgreSQL runtime role has access to BYPASSRLS")
    if owns_tables:
        raise RuntimeError("Core PostgreSQL runtime role has table owner privileges")


@contextmanager
def session_scope(*, tenant_id: str | None = None, bind: Engine | None = None) -> Iterator[Session]:
    session: Session = _SessionLocal() if bind is None else _SessionLocal(bind=bind)
    try:
        if tenant_id is None:
            tenant_id = get_tenant_id()
            if integration_access_mode() == "on-prem":
                tenant_id = os.getenv("TEST_TENANT_ID") or tenant_id

        # SET LOCAL expires at commit, including commits made by a caller inside this scope.
        def set_transaction_tenant(_session, _transaction, connection):
            connection.execute(text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": tenant_id})

        event.listen(session, "after_begin", set_transaction_tenant)
        session.connection()
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
