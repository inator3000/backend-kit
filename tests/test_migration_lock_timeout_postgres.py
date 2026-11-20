"""PostgreSQL proof that a migration statement waits only so long for a lock.

A migration's ALTER TABLE queues behind any transaction that holds the
table, and every later query on that table queues behind the ALTER. The
deploy has stopped the writer by then, so the wait is an outage: it must
end, fail the migration and let the deploy restore the previous release.
Only a real server shows what a lock wait does. The test is skipped unless
INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a postgresql+asyncpg URL whose
role may CREATE DATABASE; it works in a scratch database it creates and
drops. In CI the ``postgres-release-gate`` job sets the URL and fails if the
test is skipped.
"""

from __future__ import annotations

import os
import secrets
import textwrap
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError

from inator_backend_kit import AlembicMigrationRuntime, MigrationRuntimeConfig
from inator_backend_kit.migrations import resolve_sync_database_url

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
)


@pytest.fixture
def database_url() -> Iterator[sa.URL]:
    server_url = resolve_sync_database_url(POSTGRES_URL)
    server = sa.create_engine(server_url, isolation_level="AUTOCOMMIT")
    name = f"migration_lock_{secrets.token_hex(6)}"
    try:
        with server.connect() as connection:
            connection.execute(sa.text(f'CREATE DATABASE "{name}"'))
        url = server_url.set(database=name)
        with sa.create_engine(url).begin() as connection:
            connection.execute(sa.text("CREATE TABLE gadgets (id integer)"))
        try:
            yield url
        finally:
            with server.connect() as connection:
                connection.execute(
                    sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
                )
    finally:
        server.dispose()


def _alembic_project(root: Path) -> Path:
    versions = root / "migrations" / "versions"
    versions.mkdir(parents=True)
    (root / "migrations" / "env.py").write_text(
        textwrap.dedent(
            """
            from alembic import context

            connection = context.config.attributes["connection"]
            context.configure(connection=connection)
            with context.begin_transaction():
                context.run_migrations()
            """
        )
    )
    (root / "migrations" / "script.py.mako").write_text("")
    (versions / "0001_gadget_note.py").write_text(
        textwrap.dedent(
            """
            from alembic import op
            import sqlalchemy as sa

            revision = "0001_gadget_note"
            down_revision = None
            branch_labels = None
            depends_on = None

            def upgrade():
                op.add_column("gadgets", sa.Column("note", sa.Text()))
            """
        )
    )
    ini_path = root / "alembic.ini"
    ini_path.write_text("[alembic]\nscript_location = %(here)s/migrations\n")
    return ini_path


def _runtime(url: sa.URL, tmp_path: Path, **tuning: int) -> AlembicMigrationRuntime:
    return AlembicMigrationRuntime(
        MigrationRuntimeConfig(
            app_namespace="locktestinator3000",
            database_url=url,
            alembic_ini_path=_alembic_project(tmp_path),
            **tuning,
        )
    )


def test_a_migration_statement_gives_up_on_a_held_table_lock(
    database_url: sa.URL, tmp_path: Path
) -> None:
    runtime = _runtime(
        database_url,
        tmp_path,
        advisory_lock_timeout_seconds=30,
        statement_lock_timeout_seconds=1,
    )
    holder = sa.create_engine(database_url).connect()
    try:
        # A long report, a backup or a forgotten psql session.
        holder.begin()
        holder.execute(sa.text("LOCK TABLE gadgets IN ACCESS SHARE MODE"))

        started = time.monotonic()
        with pytest.raises(OperationalError) as raised:
            runtime.upgrade()
        waited = time.monotonic() - started
    finally:
        holder.rollback()
        holder.close()

    assert getattr(raised.value.orig, "pgcode", None) == "55P03"
    assert waited < 10
    with sa.create_engine(database_url).connect() as connection:
        columns = {c["name"] for c in sa.inspect(connection).get_columns("gadgets")}
    assert "note" not in columns


def test_a_second_migrator_still_waits_for_the_first(
    database_url: sa.URL, tmp_path: Path
) -> None:
    # The short statement limit must not cut the advisory-lock wait: a
    # second replica starting with the first waits, then finds the head.
    runtime = _runtime(
        database_url,
        tmp_path,
        advisory_lock_timeout_seconds=30,
        statement_lock_timeout_seconds=1,
    )
    holder = sa.create_engine(database_url).connect()
    holder.execute(
        sa.text("SELECT pg_advisory_lock(:id)"), {"id": runtime.advisory_lock_id}
    )
    holder.commit()

    def release() -> None:
        time.sleep(2.5)
        holder.execute(
            sa.text("SELECT pg_advisory_unlock(:id)"), {"id": runtime.advisory_lock_id}
        )
        holder.commit()

    releaser = threading.Thread(target=release)
    started = time.monotonic()
    releaser.start()
    try:
        assert runtime.upgrade() == "0001_gadget_note"
    finally:
        releaser.join()
        holder.close()
    assert time.monotonic() - started >= 2.5


def _upgrade_behind_a_table_lock(runtime: AlembicMigrationRuntime, url: sa.URL):
    holder = sa.create_engine(url).connect()
    try:
        holder.begin()
        holder.execute(sa.text("LOCK TABLE gadgets IN ACCESS SHARE MODE"))
        started = time.monotonic()
        with pytest.raises(OperationalError) as raised:
            runtime.upgrade()
        return raised.value, time.monotonic() - started
    finally:
        holder.rollback()
        holder.close()


def test_a_migration_statement_gives_up_after_ten_seconds_by_default(
    database_url: sa.URL, tmp_path: Path
) -> None:
    # No statement limit configured: the deploy fails within the default
    # instead of queueing the table's queries for the five-minute lock wait.
    runtime = _runtime(database_url, tmp_path, advisory_lock_timeout_seconds=60)

    error, waited = _upgrade_behind_a_table_lock(runtime, database_url)

    assert getattr(error.orig, "pgcode", None) == "55P03"
    assert 9 <= waited < 30


def test_a_statement_limit_turned_off_waits_the_advisory_lock_timeout(
    database_url: sa.URL, tmp_path: Path
) -> None:
    config = MigrationRuntimeConfig.from_env(
        app_namespace="locktestinator3000",
        database_url=database_url,
        alembic_ini_path=_alembic_project(tmp_path),
        environ={
            "MIGRATION_LOCK_TIMEOUT_SECONDS": "2",
            "MIGRATION_STATEMENT_LOCK_TIMEOUT_SECONDS": "off",
        },
    )
    runtime = AlembicMigrationRuntime(config)

    error, waited = _upgrade_behind_a_table_lock(runtime, database_url)

    assert getattr(error.orig, "pgcode", None) == "55P03"
    assert 1.5 <= waited < 9
