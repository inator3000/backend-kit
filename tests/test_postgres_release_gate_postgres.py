"""The release-gate runner against a real PostgreSQL server.

These tests run only when ``INATOR_KIT_RELEASE_GATE_DATABASE_URL`` names a
release server (``postgresql://postgres:release-gate@127.0.0.1:5432/postgres``)
and psycopg2 is importable, for example::

    INATOR_KIT_RELEASE_GATE_DATABASE_URL=postgresql://postgres:release-gate@127.0.0.1:5432/postgres \
        uv run --extra test pytest tests/test_postgres_release_gate_postgres.py

CI's ``postgres-release-gate`` job runs them against PostgreSQL 18.4 and fails if
any is skipped.

Each test builds a small Alembic project in a temporary directory and runs it
through the same subprocess path an application gate uses.
"""

from __future__ import annotations

import os
from pathlib import Path
import textwrap

import pytest

from inator_backend_kit import (
    AssertRevision,
    CheckMigrations,
    ConcurrentEntrypoints,
    ExpectEntrypointFailure,
    ExpectRejected,
    ExpectUpgradeFailure,
    PostgresReleaseGate,
    ReleaseGateError,
    ReleaseScenario,
    RunEntrypoint,
    SameSchemaAs,
    Step,
    Upgrade,
    release_gate_harness,
)


DATABASE_URL = os.environ.get("INATOR_KIT_RELEASE_GATE_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL,
    reason="INATOR_KIT_RELEASE_GATE_DATABASE_URL names no PostgreSQL release server",
)
psycopg2 = pytest.importorskip("psycopg2") if DATABASE_URL else None

NAMESPACE = "kitgate"
CONFLICT = 'relation "ix_items_name" already exists'

ENV = """
import os

import sqlalchemy as sa
from alembic import context
from sqlalchemy.engine import make_url

metadata = sa.MetaData()
sa.Table(
    "items",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("name", sa.Text, nullable=False),
    sa.Index("ix_items_name", "name", unique=True),
)
url = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg2")
engine = sa.create_engine(url, poolclass=sa.pool.NullPool)
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=metadata)
    with context.begin_transaction():
        context.run_migrations()
engine.dispose()
"""

BASE = """
import sqlalchemy as sa
from alembic import op

revision = "0001_items"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "items",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
    )
"""

HEAD = """
from alembic import op

revision = "0002_unique_names"
down_revision = "0001_items"
branch_labels = None
depends_on = None


def upgrade():
    {leak}
    op.create_index("ix_items_name", "items", ["name"], unique=True)
"""

LEAK = """with op.get_context().autocommit_block():
        op.execute("{statement}")"""

ENTRYPOINT = """
import os
import sys

from sqlalchemy.engine import make_url

database = make_url(os.environ["DATABASE_URL"]).database
if os.environ.get("ENTRYPOINT_REFUSES") == "1":
    sys.exit(f"entrypoint refused {database}")
print(f"entrypoint ran against {database}")
"""


# A migration entrypoint in miniature: check, create, and hold the
# transaction open long enough that a second copy started at the same time
# overlaps it. With GATE_MIGRATION_LOCK=1 it first takes a transaction-level
# advisory lock, as the kit's migration runtime does.
CONCURRENT_ENTRYPOINT = """
import os

import sqlalchemy as sa
from sqlalchemy.engine import make_url

url = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg2")
engine = sa.create_engine(url, poolclass=sa.pool.NullPool)
with engine.begin() as connection:
    if os.environ.get("GATE_MIGRATION_LOCK") == "1":
        connection.execute(sa.text("SELECT pg_advisory_xact_lock(4242)"))
    if connection.scalar(sa.text("SELECT to_regclass('migrated')")) is None:
        connection.execute(sa.text("CREATE TABLE migrated (id integer)"))
        connection.execute(sa.text("SELECT pg_sleep(2)"))
engine.dispose()
"""


def _project(root: Path, *, leak: str | None = None) -> Path:
    versions = root / "migrations" / "versions"
    versions.mkdir(parents=True)
    (root / "migrations" / "env.py").write_text(ENV, encoding="utf-8")
    (root / "migrations" / "script.py.mako").write_text("", encoding="utf-8")
    (versions / "0001_items.py").write_text(BASE, encoding="utf-8")
    head = HEAD.replace(
        "{leak}", "pass" if leak is None else LEAK.replace("{statement}", leak)
    )
    (versions / "0002_unique_names.py").write_text(
        textwrap.dedent(head), encoding="utf-8"
    )
    (root / "gate_entry.py").write_text(ENTRYPOINT, encoding="utf-8")
    (root / "gate_concurrent_entry.py").write_text(
        CONCURRENT_ENTRYPOINT, encoding="utf-8"
    )
    (root / "alembic.ini").write_text(
        "[alembic]\nscript_location = %(here)s/migrations\n", encoding="utf-8"
    )
    return root


def _gate(root: Path) -> PostgresReleaseGate:
    assert DATABASE_URL is not None and psycopg2 is not None
    harness = release_gate_harness(
        backend_root=root,
        namespace=NAMESPACE,
        purposes=("fresh", "previous", "rollback"),
        connection_factory=psycopg2.connect,
        environ={**os.environ, "DATABASE_URL": DATABASE_URL},
    )
    return PostgresReleaseGate(harness, report=lambda _line: None)


def _admin_rows(
    query: str, parameters: tuple[object, ...] = ()
) -> list[tuple[object, ...]]:
    assert psycopg2 is not None
    connection = psycopg2.connect(DATABASE_URL)
    try:
        with connection.cursor() as cursor:
            cursor.execute(query, parameters)
            return cursor.fetchall()
    finally:
        connection.close()


def _leftover_databases() -> list[tuple[object, ...]]:
    return _admin_rows(
        "SELECT datname FROM pg_database WHERE datname LIKE %s",
        (f"{NAMESPACE}_release_%",),
    )


def _execute(gate: PostgresReleaseGate, database: str, statement: str) -> None:
    assert psycopg2 is not None
    connection = psycopg2.connect(gate.harness.dsn(database))
    try:
        with connection, connection.cursor() as cursor:
            cursor.execute(statement)
    finally:
        connection.close()


class AssertRevisionIsEmpty:
    description = "database has never been migrated"

    def run(self, gate: PostgresReleaseGate, database: str, databases: object) -> None:
        assert gate.current_revisions(database) == ()


def test_a_sound_gate_passes_every_expectation_and_leaves_no_database(
    tmp_path: Path,
) -> None:
    gate = _gate(_project(tmp_path))

    report = gate.run(
        (
            ReleaseScenario(
                "fresh",
                (
                    AssertRevisionIsEmpty(),
                    Upgrade("head"),
                    CheckMigrations(),
                    AssertRevision("head"),
                    Step(
                        "seed",
                        lambda db: _execute(
                            gate, db, "INSERT INTO items (name) VALUES ('a')"
                        ),
                    ),
                    ExpectRejected(
                        "INSERT INTO items (name) VALUES (%s)",
                        ("a",),
                        constraint="ix_items_name",
                    ),
                    RunEntrypoint(module="gate_entry"),
                    ExpectEntrypointFailure(
                        reason="entrypoint refused",
                        module="gate_entry",
                        environment={"ENTRYPOINT_REFUSES": "1"},
                    ),
                ),
            ),
            ReleaseScenario(
                "previous",
                (
                    Upgrade("0001_items"),
                    Upgrade("head"),
                    Upgrade("head"),
                    SameSchemaAs("fresh"),
                ),
            ),
            ReleaseScenario(
                "rollback",
                (
                    Upgrade("0001_items"),
                    Step(
                        "take the head index name",
                        lambda db: _execute(
                            gate, db, "CREATE INDEX ix_items_name ON items (id)"
                        ),
                    ),
                    ExpectUpgradeFailure(reason=CONFLICT),
                    AssertRevision("0001_items"),
                ),
            ),
        )
    )

    assert report.head == "0002_unique_names"
    assert len(report.steps) == 16
    assert _leftover_databases() == []


@pytest.mark.parametrize(
    ("leak", "leaked"),
    [
        ("CREATE TABLE leaked_outside_the_transaction (id integer)", "leaked_outside"),
        # A sequence appears in no column default, so only its own row shows it.
        ("CREATE SEQUENCE leaked_sequence", "('sequence', 'leaked_sequence'"),
    ],
)
def test_a_failed_upgrade_that_commits_outside_its_transaction_fails_the_gate(
    tmp_path: Path,
    leak: str,
    leaked: str,
) -> None:
    gate = _gate(_project(tmp_path, leak=leak))

    with pytest.raises(ReleaseGateError, match="left schema changes") as failure:
        gate.run(
            (
                ReleaseScenario(
                    "rollback",
                    (
                        Upgrade("0001_items"),
                        Step(
                            "take the head index name",
                            lambda db: _execute(
                                gate, db, "CREATE INDEX ix_items_name ON items (id)"
                            ),
                        ),
                        ExpectUpgradeFailure(reason=CONFLICT),
                    ),
                ),
            )
        )

    assert leaked in str(failure.value)
    assert _leftover_databases() == []


def test_concurrent_entrypoints_pass_only_when_the_copies_serialise(
    tmp_path: Path,
) -> None:
    gate = _gate(_project(tmp_path))

    def plan(lock: str) -> tuple[ReleaseScenario, ...]:
        return (
            ReleaseScenario(
                "fresh",
                (
                    ConcurrentEntrypoints(
                        module="gate_concurrent_entry",
                        environment={"GATE_MIGRATION_LOCK": lock},
                        timeout=60,
                    ),
                ),
            ),
        )

    report = gate.run(plan("1"))
    assert report.steps == (
        ("fresh", "2 x python -m gate_concurrent_entry --migrate-only at once"),
    )
    with pytest.raises(ReleaseGateError, match="1 failed") as failure:
        gate.run(plan("0"))
    # The second copy's CREATE TABLE collides with the first one's in the
    # catalog (a duplicate key on pg_type or pg_class, naming the table).
    assert "exited 1" in str(failure.value)
    assert "migrated" in str(failure.value)
    assert _leftover_databases() == []


def test_an_upgrade_expected_to_fail_that_succeeds_fails_the_gate(
    tmp_path: Path,
) -> None:
    gate = _gate(_project(tmp_path))

    with pytest.raises(ReleaseGateError, match="but succeeded"):
        gate.run(
            (
                ReleaseScenario(
                    "rollback",
                    (Upgrade("0001_items"), ExpectUpgradeFailure(reason=CONFLICT)),
                ),
            )
        )
    assert _leftover_databases() == []


def test_schema_signatures_tell_two_migration_paths_apart(tmp_path: Path) -> None:
    gate = _gate(_project(tmp_path))

    with pytest.raises(ReleaseGateError, match="differ") as failure:
        gate.run(
            (
                ReleaseScenario("fresh", (Upgrade("head"),)),
                ReleaseScenario(
                    "previous",
                    (
                        Upgrade("head"),
                        Step(
                            "change a default the fresh path does not have",
                            lambda db: _execute(
                                gate,
                                db,
                                "ALTER TABLE items ALTER COLUMN name SET DEFAULT 'x'",
                            ),
                        ),
                        SameSchemaAs("fresh"),
                    ),
                ),
            )
        )

    assert "'x'::text" in str(failure.value)


def _added_columns(gate: PostgresReleaseGate, *statements: str) -> Step:
    return Step(
        "; ".join(statements),
        lambda db: [_execute(gate, db, statement) for statement in statements],
    )


def test_a_dropped_column_on_one_path_is_no_schema_difference(tmp_path: Path) -> None:
    # An upgraded database keeps the slot of every column a migration dropped;
    # a fresh install never had them. The same columns, in the same order, are
    # the same schema however their slots are numbered.
    gate = _gate(_project(tmp_path))

    report = gate.run(
        (
            ReleaseScenario(
                "fresh",
                (Upgrade("head"), _added_columns(gate, "ALTER TABLE items ADD COLUMN note text")),
            ),
            ReleaseScenario(
                "previous",
                (
                    Upgrade("head"),
                    _added_columns(
                        gate,
                        "ALTER TABLE items ADD COLUMN gone integer",
                        "ALTER TABLE items DROP COLUMN gone",
                        "ALTER TABLE items ADD COLUMN note text",
                    ),
                    SameSchemaAs("fresh"),
                ),
            ),
        )
    )

    assert ("previous", "schema matches fresh") in report.steps
    assert _leftover_databases() == []


def test_tables_created_in_another_order_are_no_schema_difference(
    tmp_path: Path,
) -> None:
    # A column's place counts within its own table: two paths that create the
    # same tables in another order give them other oids, not another schema.
    gate = _gate(_project(tmp_path))
    first = "CREATE TABLE first_extra (a integer, b text)"
    second = "CREATE TABLE second_extra (c integer, d text)"

    report = gate.run(
        (
            ReleaseScenario("fresh", (Upgrade("head"), _added_columns(gate, first, second))),
            ReleaseScenario(
                "previous",
                (Upgrade("head"), _added_columns(gate, second, first), SameSchemaAs("fresh")),
            ),
        )
    )

    assert ("previous", "schema matches fresh") in report.steps
    assert _leftover_databases() == []


def test_the_same_columns_in_another_order_are_a_schema_difference(
    tmp_path: Path,
) -> None:
    gate = _gate(_project(tmp_path))

    with pytest.raises(ReleaseGateError, match="differ") as failure:
        gate.run(
            (
                ReleaseScenario(
                    "fresh",
                    (
                        Upgrade("head"),
                        _added_columns(
                            gate,
                            "ALTER TABLE items ADD COLUMN note text",
                            "ALTER TABLE items ADD COLUMN tag text",
                        ),
                    ),
                ),
                ReleaseScenario(
                    "previous",
                    (
                        Upgrade("head"),
                        _added_columns(
                            gate,
                            "ALTER TABLE items ADD COLUMN tag text",
                            "ALTER TABLE items ADD COLUMN note text",
                        ),
                        SameSchemaAs("fresh"),
                    ),
                ),
            )
        )

    assert "'note'" in str(failure.value)
    assert _leftover_databases() == []


def test_a_statement_expected_to_be_rejected_that_succeeds_fails_and_is_not_committed(
    tmp_path: Path,
) -> None:
    gate = _gate(_project(tmp_path))
    counts: list[object] = []

    def count_items(database: str) -> None:
        assert psycopg2 is not None
        connection = psycopg2.connect(gate.harness.dsn(database))
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM items")
                counts.append(cursor.fetchone()[0])
        finally:
            connection.close()

    class ExpectRejectedThenCount:
        description = "a valid insert is expected to be rejected"

        def run(
            self, gate: PostgresReleaseGate, database: str, databases: object
        ) -> None:
            try:
                gate.expect_rejected(
                    database,
                    "INSERT INTO items (name) VALUES ('fine')",
                    constraint="ix_items_name",
                )
            finally:
                count_items(database)

    with pytest.raises(ReleaseGateError, match="expected to be rejected"):
        gate.run(
            (ReleaseScenario("fresh", (Upgrade("head"), ExpectRejectedThenCount())),)
        )

    assert counts == [0]
