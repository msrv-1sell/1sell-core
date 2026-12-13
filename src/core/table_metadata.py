from collections import OrderedDict
from threading import Lock
from weakref import WeakKeyDictionary

from sqlalchemy import MetaData, Table, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import Pool


_SCOPE = text("""
    SELECT current_user, pg_catalog.current_database(), pg_catalog.pg_postmaster_start_time(),
           CASE WHEN pg_catalog.current_schemas(true) = ARRAY['pg_catalog', 'public']::name[]
                THEN pg_catalog.has_table_privilege(
                    pg_catalog.to_regclass('public.alembic_version'), 'SELECT'
                )
                AND CASE WHEN pg_catalog.pg_current_xact_id_if_assigned() IS NOT NULL THEN NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_locks
                    WHERE pid = pg_catalog.pg_backend_pid() AND granted
                      AND locktype IN ('relation', 'object')
                      AND mode IN ('ShareUpdateExclusiveLock', 'ShareLock', 'ShareRowExclusiveLock',
                                   'ExclusiveLock', 'AccessExclusiveLock')
                ) ELSE true END
                ELSE false
           END AS cacheable
""")
_REVISION = text("SELECT version_num, xmin::text FROM public.alembic_version ORDER BY version_num")

# Several generations can coexist while older transactions or other roles still hold a connection.
_GENERATIONS_PER_POOL = 4
_tables_by_pool: WeakKeyDictionary[Pool, OrderedDict[tuple, dict[str, Table]]] = WeakKeyDictionary()
_cache_lock = Lock()


def reflected_tables(session: Session, *names: str) -> tuple[Table, ...]:
    """Reuse read-only SQLAlchemy definitions while running all data queries in the caller's session."""
    connection = session.connection()
    revision = ()
    if connection.dialect.name == "postgresql" and not connection.get_execution_options().get("schema_translate_map"):
        role, database, server_start, cacheable = connection.execute(_SCOPE).one()
        if cacheable:
            revision = tuple((version, xmin) for version, xmin in connection.execute(_REVISION))

    if not revision:
        # A transaction's own DDL can be visible before Alembic writes the revision, and may roll back.
        # Alternate schemas and databases without tracking also use reflection local to this call.
        metadata = MetaData()
        return tuple(Table(name, metadata, autoload_with=connection) for name in names)

    # xmin changes even if the same Alembic revision is reached again after a downgrade.
    generation = (role, database, server_start, revision)
    pool = connection.engine.pool
    with _cache_lock:
        generations = _tables_by_pool.setdefault(pool, OrderedDict())
        cached = generations.setdefault(generation, {})
        generations.move_to_end(generation)
        if len(generations) > _GENERATIONS_PER_POOL:
            generations.popitem(last=False)
        known = {name: cached[name] for name in names if name in cached}
        missing = [name for name in names if name not in known]
        if not missing:
            return tuple(known[name] for name in names)

    # Reflect privately, outside the lock. A PostgreSQL wait must not block other cache lookups.
    metadata = MetaData()
    known.update({name: Table(name, metadata, autoload_with=connection) for name in missing})

    with _cache_lock:
        current = generations.get(generation)
        if current is None:
            return tuple(known[name] for name in names)
        for name, table in known.items():
            current.setdefault(name, table)
        return tuple(current[name] for name in names)
