from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import subprocess
import textwrap
from typing import Any

import pytest
from sqlalchemy.dialects.postgresql.asyncpg import PGDialect_asyncpg
from sqlalchemy.dialects.postgresql.psycopg2 import PGDialect_psycopg2
from sqlalchemy.engine import make_url

from inator_backend_kit import (
    PostgresReleaseCleanupError,
    PostgresReleaseHarness,
    PostgresTemporaryDatabasePolicy,
)


class RecordingCursor:
    def __init__(self, events: list[tuple[object, ...]]) -> None:
        self.events = events
        self.closed = False

    def execute(
        self,
        query: str,
        parameters: Sequence[object] | None = None,
    ) -> None:
        self.events.append(("execute", " ".join(query.split()), parameters))

    def close(self) -> None:
        self.closed = True
        self.events.append(("cursor-close",))


class RecordingConnection:
    def __init__(self, events: list[tuple[object, ...]]) -> None:
        self.events = events
        self.autocommit = False
        self.closed = False
        self.cursor_instance = RecordingCursor(events)

    def cursor(self) -> RecordingCursor:
        self.events.append(("cursor",))
        return self.cursor_instance

    def close(self) -> None:
        self.closed = True
        self.events.append(("connection-close",))


class RecordingConnections:
    def __init__(self) -> None:
        self.dsns: list[str] = []
        self.events: list[tuple[object, ...]] = []
        self.connections: list[RecordingConnection] = []

    def __call__(self, dsn: str) -> RecordingConnection:
        self.dsns.append(dsn)
        connection = RecordingConnection(self.events)
        self.connections.append(connection)
        return connection


class RecordingProcesses:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(
        self,
        command: list[str],
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((command, kwargs))
        action = command[5]
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=f"{action} output\n" if kwargs["capture_output"] else None,
            stderr="" if kwargs["capture_output"] else None,
        )


def _write_alembic_project(root: Path) -> Path:
    versions = root / "migrations" / "versions"
    versions.mkdir(parents=True)
    (root / "migrations" / "env.py").write_text("", encoding="utf-8")
    (root / "migrations" / "script.py.mako").write_text("", encoding="utf-8")
    (versions / "0001_base.py").write_text(
        textwrap.dedent(
            """
            revision = "0001_base"
            down_revision = None
            branch_labels = None
            depends_on = None
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    (versions / "0002_head.py").write_text(
        textwrap.dedent(
            """
            revision = "0002_head"
            down_revision = "0001_base"
            branch_labels = None
            depends_on = None
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    ini = root / "alembic.ini"
    ini.write_text(
        "[alembic]\nscript_location = %(here)s/migrations\n",
        encoding="utf-8",
    )
    return ini


def _harness(
    tmp_path: Path,
    *,
    database_url: str = (
        "postgresql+asyncpg://release:release-gate@postgres/postgres"
    ),
    connections: RecordingConnections | None = None,
    processes: RecordingProcesses | None = None,
    allowed_ports: frozenset[int | None] = frozenset({None, 5432}),
) -> PostgresReleaseHarness:
    ini = _write_alembic_project(tmp_path)
    return PostgresReleaseHarness(
        backend_root=tmp_path,
        alembic_ini=ini,
        database_url=database_url,
        database_policy=PostgresTemporaryDatabasePolicy(
            namespace="test",
            purposes=frozenset({"fresh", "previous", "rollback"}),
        ),
        admin_username="release",
        admin_password="release-gate",
        allowed_hosts=frozenset({"postgres", "localhost"}),
        connection_factory=connections or RecordingConnections(),
        process_runner=processes or RecordingProcesses(),
        base_environment={"RELEASE_MARKER": "1"},
        allowed_ports=allowed_ports,
    )


def test_database_policy_generates_only_bounded_disposable_names() -> None:
    policy = PostgresTemporaryDatabasePolicy(
        namespace="money",
        purposes=frozenset({"fresh", "rollback"}),
    )

    database = policy.name_for("fresh", "0123456789ab")

    assert database == "money_release_fresh_0123456789ab"
    assert policy.validate(database) == database
    with pytest.raises(ValueError, match="unsupported"):
        policy.name_for("production", "0123456789ab")
    with pytest.raises(ValueError, match="12 lowercase hex"):
        policy.name_for("fresh", "not-random")
    for unsafe in (
        "postgres",
        "money_release_fresh_0123456789ab;drop",
        "other_release_fresh_0123456789ab",
        "money_release_unknown_0123456789ab",
    ):
        with pytest.raises(RuntimeError, match="unsafe target"):
            policy.validate(unsafe)


def test_database_policy_rejects_names_that_postgresql_would_truncate() -> None:
    with pytest.raises(ValueError, match="exceeds 63 bytes"):
        PostgresTemporaryDatabasePolicy(
            namespace="application_with_an_excessively_long_database_namespace",
            purposes=frozenset({"previous_head_upgrade"}),
        )


@pytest.mark.parametrize(
    ("database_url", "message"),
    [
        ("sqlite:///postgres", "requires a postgresql"),
        (
            "postgresql://wrong:release-gate@postgres/postgres",
            "dedicated release-gate credentials",
        ),
        (
            "postgresql://release:wrong@postgres/postgres",
            "dedicated release-gate credentials",
        ),
        (
            "postgresql://release:release-gate@postgres/application",
            "selects the postgres database",
        ),
        (
            "postgresql://release:release-gate@production/postgres",
            "unapproved database host",
        ),
    ],
)
def test_harness_rejects_unsafe_administrator_urls(
    tmp_path: Path,
    database_url: str,
    message: str,
) -> None:
    with pytest.raises(RuntimeError, match=message):
        _harness(tmp_path, database_url=database_url)


@pytest.mark.parametrize(
    ("dialect_name", "query", "effective_key", "effective_value"),
    (
        ("asyncpg", "host=production", "host", "production"),
        ("asyncpg", "database=production", "database", "production"),
        ("psycopg2", "dbname=production", "dbname", "production"),
        ("psycopg2", "user=other&password=other", "user", "other"),
        ("psycopg2", "password=other", "password", "other"),
    ),
)
def test_harness_rejects_query_parameters_used_as_driver_target_overrides(
    tmp_path: Path,
    dialect_name: str,
    query: str,
    effective_key: str,
    effective_value: str,
) -> None:
    database_url = "postgresql://release:release-gate@postgres/postgres?" + query
    dialect = PGDialect_asyncpg() if dialect_name == "asyncpg" else PGDialect_psycopg2()
    _positional, effective = dialect.create_connect_args(make_url(database_url))
    assert effective[effective_key] == effective_value

    with pytest.raises(RuntimeError, match="query parameters"):
        _harness(tmp_path, database_url=database_url)


def test_harness_validates_the_administrator_port_with_compatible_defaults(
    tmp_path: Path,
) -> None:
    explicit_default = _harness(
        tmp_path / "default",
        database_url=("postgresql://release:release-gate@postgres:5432/postgres"),
    )
    assert explicit_default.validated_admin_url().port == 5432

    non_default_url = "postgresql://release:release-gate@postgres:6543/postgres"
    with pytest.raises(RuntimeError, match="unapproved database port"):
        _harness(tmp_path / "rejected", database_url=non_default_url)

    explicitly_allowed = _harness(
        tmp_path / "allowed",
        database_url=non_default_url,
        allowed_ports=frozenset({6543}),
    )
    assert explicitly_allowed.validated_admin_url().port == 6543


def test_target_urls_and_environments_preserve_only_validated_authority(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)
    database = harness.database_policy.name_for("fresh", "0123456789ab")

    target = harness.database_url_for(database)
    environment = harness.database_environment(database)

    assert target.drivername == "postgresql+asyncpg"
    assert target.database == database
    assert target.host == "postgres"
    assert environment["RELEASE_MARKER"] == "1"
    assert environment["DATABASE_URL"].endswith(f"@postgres/{database}")
    assert harness.dsn(database).startswith("postgresql://release:release-gate@")
    assert harness.admin_dsn().endswith("@postgres/postgres")
    with pytest.raises(ValueError, match="PostgreSQL backend"):
        harness.database_url_for(database, drivername="sqlite+pysqlite")


def test_create_and_drop_use_autocommit_and_terminate_active_sessions(
    tmp_path: Path,
) -> None:
    connections = RecordingConnections()
    harness = _harness(tmp_path, connections=connections)
    database = harness.database_policy.name_for("fresh", "0123456789ab")

    harness.create_database(database)
    harness.drop_database(database)

    assert len(connections.connections) == 2
    assert all(connection.autocommit for connection in connections.connections)
    assert all(connection.closed for connection in connections.connections)
    assert all(
        connection.cursor_instance.closed for connection in connections.connections
    )
    executions = [event for event in connections.events if event[0] == "execute"]
    assert executions[0][1] == f'CREATE DATABASE "{database}"'
    assert "pg_terminate_backend" in executions[1][1]
    assert executions[1][2] == (database,)
    assert executions[2][1] == f'DROP DATABASE IF EXISTS "{database}"'

    with pytest.raises(RuntimeError, match="unsafe target"):
        harness.drop_database("postgres")
    assert len(connections.connections) == 2


def test_alembic_commands_are_injected_and_bound_to_the_target_database(
    tmp_path: Path,
) -> None:
    processes = RecordingProcesses()
    harness = _harness(tmp_path, processes=processes)
    database = harness.database_policy.name_for("fresh", "0123456789ab")

    harness.upgrade(database, "0001_base")
    harness.check_migrations(database)
    assert harness.history(database, "0001_base:head") == "history output\n"
    assert harness.current(database) == "current output\n"
    assert harness.heads(database) == "heads output\n"
    harness.assert_at_head(database)

    command_tails = [call[0][5:] for call in processes.calls]
    assert command_tails == [
        ["upgrade", "0001_base"],
        ["check"],
        ["history", "--indicate-current", "--rev-range", "0001_base:head"],
        ["current"],
        ["heads"],
        ["current", "--check-heads"],
    ]
    for _command, kwargs in processes.calls:
        assert kwargs["cwd"] == tmp_path
        assert kwargs["check"] is True
        assert kwargs["text"] is True
        assert kwargs["env"]["DATABASE_URL"].endswith(f"@postgres/{database}")


def test_revision_history_is_read_from_the_application_alembic_graph(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)

    assert harness.head_revision() == "0002_head"
    assert harness.linear_history() == ("0002_head", "0001_base")
    with pytest.raises(RuntimeError, match="Unknown Alembic revision"):
        harness.linear_history("missing")


def test_temporary_database_lifecycle_cleans_up_in_reverse_order(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)
    events: list[tuple[str, str]] = []

    with harness.temporary_databases(
        ("fresh", "rollback"),
        token="0123456789ab",
        create_database=lambda database: events.append(("create", database)),
        drop_database=lambda database: events.append(("drop", database)),
    ) as databases:
        events.append(("body", databases["fresh"]))

    assert events == [
        ("create", "test_release_fresh_0123456789ab"),
        ("create", "test_release_rollback_0123456789ab"),
        ("body", "test_release_fresh_0123456789ab"),
        ("drop", "test_release_rollback_0123456789ab"),
        ("drop", "test_release_fresh_0123456789ab"),
    ]


def test_creation_failure_removes_every_possibly_created_database_once(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)
    events: list[tuple[str, str]] = []

    def create(database: str) -> None:
        events.append(("create", database))
        if "rollback" in database:
            raise RuntimeError("create failed")

    with pytest.raises(RuntimeError, match="create failed"):
        with harness.temporary_databases(
            ("fresh", "rollback"),
            token="0123456789ab",
            create_database=create,
            drop_database=lambda database: events.append(("drop", database)),
        ):
            pytest.fail("lifecycle yielded after a create failure")

    assert events == [
        ("create", "test_release_fresh_0123456789ab"),
        ("create", "test_release_rollback_0123456789ab"),
        ("drop", "test_release_rollback_0123456789ab"),
        ("drop", "test_release_fresh_0123456789ab"),
    ]


def test_cleanup_failure_is_raised_without_masking_a_primary_failure(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)

    def fail_drop(_database: str) -> None:
        raise RuntimeError("drop failed")

    with pytest.raises(PostgresReleaseCleanupError) as cleanup:
        with harness.temporary_databases(
            ("fresh",),
            token="0123456789ab",
            create_database=lambda _database: None,
            drop_database=fail_drop,
        ):
            pass
    assert cleanup.value.failures[0][0] == "test_release_fresh_0123456789ab"

    with pytest.raises(ValueError, match="body failed") as primary:
        with harness.temporary_databases(
            ("fresh",),
            token="0123456789ab",
            create_database=lambda _database: None,
            drop_database=fail_drop,
        ):
            raise ValueError("body failed")
    assert any("Failed to remove PostgreSQL" in note for note in primary.value.__notes__)
