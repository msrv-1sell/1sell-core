import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Barrier, Event
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from src.core import db
from src.core import table_metadata
from src.core.table_metadata import reflected_tables


pytestmark = pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="requires dedicated PostgreSQL")


@pytest.fixture(scope="session", autouse=True)
def setup_test_database():
    yield


@pytest.fixture(autouse=True)
def clean_database():
    yield


@pytest.fixture
def temporary_postgres():
    with ExitStack() as cleanup:
        def create_database(value_type="text"):
            name = f"metadata_test_{uuid4().hex}"
            with db._engine.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
                admin.exec_driver_sql(f"CREATE DATABASE {name}")

            def drop_database():
                with db._engine.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
                    admin.exec_driver_sql(f"DROP DATABASE {name}")

            cleanup.callback(drop_database)
            engine = create_engine(db._engine.url.set(database=name))
            cleanup.callback(engine.dispose)
            with engine.begin() as connection:
                connection.exec_driver_sql("CREATE TABLE alembic_version (version_num varchar(64) PRIMARY KEY)")
                connection.exec_driver_sql("INSERT INTO alembic_version VALUES ('probe_v1')")
                connection.exec_driver_sql(
                    f"CREATE TABLE metadata_probe (tenant text PRIMARY KEY, value {value_type})"
                )
            return engine

        yield create_database


def test_concurrent_first_reads_share_one_definition_and_keep_live_rows(temporary_postgres):
    engine = temporary_postgres()
    barrier = Barrier(4)

    def load_table(_):
        with Session(engine) as session:
            barrier.wait(timeout=5)
            table, = reflected_tables(session, "metadata_probe")
            return table

    with ThreadPoolExecutor(max_workers=4) as threads:
        definitions = list(threads.map(load_table, range(4)))
    shared = definitions[0]
    assert all(table is shared for table in definitions)
    with engine.begin() as writer:
        writer.execute(shared.insert().values(tenant="synthetic", value="new"))
    with Session(engine) as session:
        table, = reflected_tables(session, "metadata_probe")
        assert table is shared
        assert session.scalar(select(table.c.value)) == "new"


@pytest.mark.parametrize("upgrade_while_reflecting", [False, True])
def test_slow_cold_reflection_does_not_block_other_lookups(
    temporary_postgres, monkeypatch, upgrade_while_reflecting,
):
    engine = temporary_postgres()
    with engine.begin() as writer:
        writer.exec_driver_sql("CREATE TABLE cold_probe (id integer)")

    def lookup(name):
        with Session(engine) as session:
            table, = reflected_tables(session, name)
            return table

    warm = lookup("metadata_probe")
    started, release = Event(), Event()
    original_table = table_metadata.Table

    def slow_reflection(name, *args, **kwargs):
        if name == "cold_probe":
            started.set()
            assert release.wait(timeout=10)
        return original_table(name, *args, **kwargs)

    monkeypatch.setattr(table_metadata, "Table", slow_reflection)
    with ThreadPoolExecutor(max_workers=2) as threads:
        cold = threads.submit(lookup, "cold_probe")
        try:
            assert started.wait(timeout=5)
            if upgrade_while_reflecting:
                with engine.begin() as writer:
                    writer.exec_driver_sql("ALTER TABLE metadata_probe ADD COLUMN after_upgrade integer")
                    writer.exec_driver_sql("UPDATE alembic_version SET version_num = 'probe_v2'")
                current = threads.submit(lookup, "metadata_probe").result(timeout=5)
                assert current is not warm and "after_upgrade" in current.c
            else:
                current = threads.submit(lookup, "metadata_probe").result(timeout=5)
                assert current is warm
            assert not cold.done()
        finally:
            release.set()
        assert cold.result(timeout=5).name == "cold_probe"
        assert lookup("metadata_probe") is current


def test_database_switch_and_pool_replacement_are_independent(temporary_postgres):
    first = temporary_postgres()
    second = temporary_postgres("integer")
    with Session(first) as session:
        table, = reflected_tables(session, "metadata_probe")
    with Session(second) as session:
        other_table, = reflected_tables(session, "metadata_probe")
        assert other_table is not table
        assert other_table.c.value.type.python_type is int
    assert table.c.value.type.python_type is str
    first.dispose()
    with Session(first) as session:
        new_table, = reflected_tables(session, "metadata_probe")
        assert new_table is not table
        assert new_table.c.value.type.python_type is str


def test_schema_upgrade_downgrade_and_transaction_rollback_refresh_metadata(temporary_postgres):
    engine = temporary_postgres()
    with Session(engine) as session:
        original, = reflected_tables(session, "metadata_probe")
    with engine.begin() as migration:
        migration.exec_driver_sql("ALTER TABLE metadata_probe ADD COLUMN added integer")
        migration.exec_driver_sql("UPDATE alembic_version SET version_num = 'probe_v2'")
    with Session(engine) as session:
        upgraded, = reflected_tables(session, "metadata_probe")
        assert "added" in upgraded.c and "added" not in original.c
    with engine.begin() as migration:
        migration.exec_driver_sql("ALTER TABLE metadata_probe DROP COLUMN added")
        migration.exec_driver_sql("UPDATE alembic_version SET version_num = 'probe_v1'")
    with Session(engine) as session:
        downgraded, = reflected_tables(session, "metadata_probe")
        assert downgraded is not original and "added" not in downgraded.c
        session.connection().exec_driver_sql("ALTER TABLE metadata_probe ADD COLUMN transient integer")
        session.connection().exec_driver_sql("UPDATE alembic_version SET version_num = 'probe_v2'")
        uncommitted, = reflected_tables(session, "metadata_probe")
        assert "transient" in uncommitted.c
        session.rollback()
        restored, = reflected_tables(session, "metadata_probe")
        assert "transient" not in restored.c and "added" not in restored.c


@pytest.mark.parametrize("warm", [False, True])
def test_ddl_rollback_before_revision_change_does_not_publish_local_columns(temporary_postgres, warm):
    engine = temporary_postgres()
    if warm:
        with Session(engine) as session:
            reflected_tables(session, "metadata_probe")
    with Session(engine) as session:
        session.connection().exec_driver_sql("ALTER TABLE metadata_probe ADD COLUMN transient integer")
        altered, = reflected_tables(session, "metadata_probe")
        assert "transient" in altered.c
        session.rollback()
    with Session(engine) as session:
        original, = reflected_tables(session, "metadata_probe")
        assert "transient" not in original.c


def test_late_old_revision_read_does_not_displace_current_metadata(temporary_postgres):
    engine = temporary_postgres()
    paused, release = Event(), Event()

    @event.listens_for(engine, "after_cursor_execute")
    def wait_after_old_revision(connection, _cursor, statement, _parameters, _context, _executemany):
        if statement == str(table_metadata._REVISION) and connection.info.pop("pause_revision", False):
            paused.set()
            assert release.wait(timeout=10)

    def lookup(pause_revision=False):
        with Session(engine) as session:
            if pause_revision:
                session.connection().info["pause_revision"] = True
            table, = reflected_tables(session, "metadata_probe")
            return table

    with ThreadPoolExecutor(max_workers=1) as threads:
        old = threads.submit(lookup, True)
        try:
            assert paused.wait(timeout=5)
            with engine.begin() as writer:
                writer.exec_driver_sql("ALTER TABLE metadata_probe ADD COLUMN after_upgrade integer")
                writer.exec_driver_sql("UPDATE alembic_version SET version_num = 'probe_v2'")
            current = lookup()
            assert "after_upgrade" in current.c
        finally:
            release.set()
        old.result(timeout=5)
    assert lookup() is current


def test_uncommitted_revision_update_does_not_block_warm_lookup(temporary_postgres):
    engine = temporary_postgres()
    with Session(engine) as session:
        original, = reflected_tables(session, "metadata_probe")
    with engine.begin() as writer:
        writer.exec_driver_sql("UPDATE alembic_version SET version_num = 'probe_v2'")
        with Session(engine) as reader:
            reader.connection().exec_driver_sql("SET LOCAL lock_timeout = '1s'")
            during_update, = reflected_tables(reader, "metadata_probe")
            assert during_update is original
    with Session(engine) as session:
        committed, = reflected_tables(session, "metadata_probe")
        assert committed is not original


def test_temporary_schema_never_reuses_public_definition(temporary_postgres):
    engine = temporary_postgres()
    with Session(engine) as session:
        public_table, = reflected_tables(session, "metadata_probe")
        session.connection().exec_driver_sql("CREATE TEMP TABLE metadata_probe (temporary_column integer)")
        temporary_table, = reflected_tables(session, "metadata_probe")
        assert "temporary_column" in temporary_table.c and "value" not in temporary_table.c
        session.rollback()
        restored, = reflected_tables(session, "metadata_probe")
        assert restored is public_table


def test_role_without_revision_access_falls_back_and_rls_controls_live_rows(temporary_postgres):
    engine = temporary_postgres()
    role = f"metadata_read_{uuid4().hex}"
    with engine.begin() as connection:
        connection.exec_driver_sql(f"CREATE ROLE {role} NOSUPERUSER NOBYPASSRLS")
        connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
        connection.exec_driver_sql(f"GRANT SELECT ON metadata_probe TO {role}")
        connection.exec_driver_sql("INSERT INTO metadata_probe VALUES ('a', 'first'), ('b', 'second')")
        connection.exec_driver_sql("ALTER TABLE metadata_probe ENABLE ROW LEVEL SECURITY")
        connection.exec_driver_sql("""
            CREATE POLICY metadata_probe_tenant ON metadata_probe
            USING (tenant = current_setting('app.tenant_id', true))
        """)
    try:
        with Session(engine) as session:
            owner_table, = reflected_tables(session, "metadata_probe")
            session.connection().exec_driver_sql(f"SET LOCAL ROLE {role}")
            first, = reflected_tables(session, "metadata_probe")
            second, = reflected_tables(session, "metadata_probe")
            assert first is not owner_table and first is not second
        with engine.begin() as connection:
            connection.exec_driver_sql(f"GRANT SELECT ON alembic_version TO {role}")
        with Session(engine) as session:
            connection = session.connection()
            connection.exec_driver_sql(f"SET LOCAL ROLE {role}")
            a, = reflected_tables(session, "metadata_probe")
            connection.exec_driver_sql("SET LOCAL app.tenant_id = 'a'")
            assert session.scalars(select(a.c.value)).all() == ["first"]
            connection.exec_driver_sql("SET LOCAL app.tenant_id = 'b'")
            b, = reflected_tables(session, "metadata_probe")
            assert b is a and a is not owner_table
            assert session.scalars(select(b.c.value)).all() == ["second"]
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP OWNED BY {role}")
            connection.exec_driver_sql(f"DROP ROLE {role}")
