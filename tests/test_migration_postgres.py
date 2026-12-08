from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files
import os
from threading import Barrier
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest

from lighthouse.bootstrap import migration_sql
from lighthouse.repository import PostgresRepository


@pytest.fixture
def migration_dsn():
    base_dsn = os.environ.get("TEST_DATABASE_URL")
    if not base_dsn:
        pytest.skip("TEST_DATABASE_URL is not configured")
    schema = sql.Identifier(f"migration_test_{uuid4().hex}")
    with psycopg.connect(base_dsn, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            yield make_conninfo(
                base_dsn,
                options=f"-c search_path={schema.as_string(connection)} -c lock_timeout=5000",
            )
        finally:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


def test_full_migration_rolls_back_when_a_later_statement_fails(migration_dsn):
    repository = PostgresRepository(migration_dsn)
    with pytest.raises(psycopg.errors.DivisionByZero):
        repository.migrate(migration_sql() + "\nSELECT 1 / 0;")
    with psycopg.connect(migration_dsn) as connection:
        assert connection.execute("SELECT to_regclass('lh_targets')").fetchone() == (None,)
        assert connection.execute("SELECT to_regclass('lh_schema_migrations')").fetchone() == (None,)
    repository.migrate(migration_sql())
    with psycopg.connect(migration_dsn) as connection:
        assert connection.execute(
            "SELECT to_regclass('lh_warehouse_federation_outbox') IS NOT NULL"
        ).fetchone() == (True,)


def test_concurrent_migrations_apply_once_and_migrate_skips_active_tables(migration_dsn):
    repository = PostgresRepository(migration_dsn)
    bundle = migration_sql() + "\nCREATE TABLE test_apply_once (id integer);"
    ready = Barrier(2, timeout=10)

    def migrate():
        ready.wait()
        repository.migrate(bundle)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(migrate), pool.submit(migrate)
        first.result(timeout=20)
        second.result(timeout=20)

    with psycopg.connect(migration_dsn) as connection:
        connection.execute("LOCK TABLE lh_targets IN ACCESS SHARE MODE")
        repository.migrate(bundle)
        assert connection.execute("SELECT count(*) FROM lh_schema_migrations").fetchone() == (1,)


def test_migration_preserves_data_from_legacy_untracked_schema(migration_dsn):
    repository = PostgresRepository(migration_dsn)
    scripts = sorted(
        (script for script in files("lighthouse.sql").iterdir() if script.name.endswith(".sql")),
        key=lambda script: script.name,
    )
    legacy = "\n".join(script.read_text(encoding="utf-8") for script in scripts)
    with psycopg.connect(migration_dsn, autocommit=True) as connection:
        connection.execute(legacy)
    old_workspace = repository.create_workspace(
        name="pre-upgrade", data_target_id=None, system_target_id=None
    )
    repository.migrate(migration_sql())
    assert repository.get_workspace(old_workspace.id).name == "pre-upgrade"
