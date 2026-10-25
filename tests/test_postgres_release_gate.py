"""Release-gate runner decisions, without a PostgreSQL server.

These tests drive the runner through its injected seams: a scripted process
runner plays Alembic, and a gate subclass reads revisions and schema from an
in-memory world instead of a server.  The same behaviour against real
PostgreSQL is in ``test_postgres_release_gate_postgres.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
import subprocess
import textwrap
import threading
from typing import Any

import pytest
from sqlalchemy.engine import make_url

from inator_backend_kit import (
    AssertRevision,
    ConcurrentEntrypoints,
    ExpectCheckFailure,
    ExpectDowngradeFailure,
    ExpectEntrypointFailure,
    ExpectRejected,
    ExpectUpgradeFailure,
    PostgresReleaseGate,
    PostgresReleaseHarness,
    PostgresTemporaryDatabasePolicy,
    ReleaseGateError,
    ReleaseRevisions,
    ReleaseScenario,
    RunEntrypoint,
    SameSchemaAs,
    SchemaSignature,
    Step,
    Upgrade,
    release_gate_harness,
)


ADMIN_URL = "postgresql://postgres:release-gate@postgres/postgres"
TOKEN = "0123456789ab"
REVISIONS = (
    ("0001_base", None, "0001_base.py"),
    ("a1b2c3d4e5f6", "0001_base", "0002_add_items.py"),
    ("0003_previous", "a1b2c3d4e5f6", "0003_previous.py"),
    ("0004_head", "0003_previous", "0004_head.py"),
)


def _write_alembic_project(root: Path, revisions=REVISIONS) -> Path:
    versions = root / "migrations" / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    (root / "migrations" / "env.py").write_text("", encoding="utf-8")
    (root / "migrations" / "script.py.mako").write_text("", encoding="utf-8")
    for revision, parent, filename in revisions:
        (versions / filename).write_text(
            textwrap.dedent(
                f"""
                revision = {revision!r}
                down_revision = {parent!r}
                branch_labels = None
                depends_on = None
                BATCH = 500
                """
            ).strip()
            + "\n",
            encoding="utf-8",
        )
    ini = root / "alembic.ini"
    ini.write_text(
        "[alembic]\nscript_location = %(here)s/migrations\n", encoding="utf-8"
    )
    return ini


Migration = Callable[["World", str, str], subprocess.CompletedProcess[str]]


@dataclass
class World:
    """What the fake server holds per database, and how "Alembic" behaves."""

    revisions: dict[str, tuple[str, ...]] = field(default_factory=dict)
    schemas: dict[str, SchemaSignature] = field(default_factory=dict)
    created: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    commands: list[tuple[list[str], dict[str, Any]]] = field(default_factory=list)
    upgrade: Migration | None = None
    downgrade: Migration | None = None
    module: Migration | None = None

    def run(
        self, command: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        self.commands.append((command, kwargs))
        database = make_url(kwargs["env"]["DATABASE_URL"]).database
        assert database is not None
        if command[1:3] == ["-m", "alembic"]:
            action, arguments = command[5], command[6:]
            target = arguments[0] if arguments else ""
            behaviour = {"upgrade": self.upgrade, "downgrade": self.downgrade}.get(
                action
            )
            if behaviour is not None:
                return behaviour(self, database, target)
            return completed(0)
        assert self.module is not None
        return self.module(self, database, " ".join(command[2:]))


def completed(
    returncode: int, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        ["fake"], returncode, stdout=stdout, stderr=stderr
    )


def migrate_to_target(
    world: World, database: str, target: str
) -> subprocess.CompletedProcess[str]:
    world.revisions[database] = ("0004_head",) if target == "head" else (target,)
    world.schemas[database] = (("table", "items"),) if target != "0001_base" else ()
    return completed(0)


class WorldGate(PostgresReleaseGate):
    """Reads the database through the world instead of a PostgreSQL server."""

    def __init__(self, harness: PostgresReleaseHarness, world: World) -> None:
        # The world has no server whose locale could be checked.
        super().__init__(
            harness, report=lambda _line: None, require_unicode_case_folding=False
        )
        self.world = world

    def current_revisions(self, database: str) -> tuple[str, ...]:
        return self.world.revisions.get(database, ())

    def schema_signature(self, database: str) -> SchemaSignature:
        return self.world.schemas.get(database, ())


def _harness(tmp_path: Path, world: World, **overrides: Any) -> PostgresReleaseHarness:
    options: dict[str, Any] = {
        "backend_root": tmp_path,
        "alembic_ini": _write_alembic_project(tmp_path),
        "database_url": ADMIN_URL,
        "database_policy": PostgresTemporaryDatabasePolicy(
            namespace="gate",
            purposes=frozenset({"fresh", "previous", "rollback"}),
        ),
        "admin_username": "postgres",
        "admin_password": "release-gate",
        "allowed_hosts": frozenset({"postgres"}),
        "connection_factory": _no_connections,
        "process_runner": world.run,
        "base_environment": {"PATH": "/usr/bin"},
    }
    options.update(overrides)
    return PostgresReleaseHarness(**options)


def _no_connections(_dsn: str) -> Any:
    raise AssertionError("this test must not open a database connection")


def _run(
    gate: PostgresReleaseGate,
    world: World,
    *scenarios: ReleaseScenario,
):
    return gate.run(
        scenarios,
        token=TOKEN,
        create_database=world.created.append,
        drop_database=world.dropped.append,
    )


def _database(purpose: str) -> str:
    return f"gate_release_{purpose}_{TOKEN}"


def _rollback_world(
    tmp_path: Path, failing_upgrade: Migration
) -> tuple[World, WorldGate]:
    world = World(upgrade=migrate_to_target)
    gate = WorldGate(_harness(tmp_path, world), world)

    def upgrade(
        world: World, database: str, target: str
    ) -> subprocess.CompletedProcess[str]:
        if target == "head":
            return failing_upgrade(world, database, target)
        return migrate_to_target(world, database, target)

    world.upgrade = upgrade
    return world, gate


def _rollback_scenario(**expectation: Any) -> ReleaseScenario:
    return ReleaseScenario(
        "rollback",
        (
            Upgrade("0003_previous"),
            ExpectUpgradeFailure(
                reason='relation "ix_items_name" already exists', **expectation
            ),
        ),
    )


def test_a_rolled_back_expected_failure_passes_and_every_step_is_reported(
    tmp_path: Path,
) -> None:
    world, gate = _rollback_world(
        tmp_path,
        lambda _world, _database, _target: completed(
            1,
            stderr='psycopg2.errors.DuplicateTable: relation "ix_items_name" already exists',
        ),
    )

    report = _run(
        gate,
        world,
        ReleaseScenario(
            "fresh", (Upgrade("0003_previous"), AssertRevision("0003_previous"))
        ),
        _rollback_scenario(),
    )

    assert report.head == "0004_head"
    assert [purpose for purpose, _description in report.steps] == [
        "fresh",
        "fresh",
        "rollback",
        "rollback",
    ]
    assert world.revisions[_database("rollback")] == ("0003_previous",)
    assert world.dropped == [_database("rollback"), _database("fresh")]


def test_an_expected_failure_that_succeeds_fails_the_gate_and_drops_the_databases(
    tmp_path: Path,
) -> None:
    world, gate = _rollback_world(tmp_path, migrate_to_target)

    with pytest.raises(
        ReleaseGateError, match="expected to fail .* but succeeded"
    ) as failure:
        _run(gate, world, _rollback_scenario())

    assert any("[rollback]" in note for note in failure.value.__notes__)
    assert world.dropped == [_database("rollback")]


def test_a_failure_for_another_reason_fails_the_gate_and_shows_the_output(
    tmp_path: Path,
) -> None:
    world, gate = _rollback_world(
        tmp_path,
        lambda _world, _database, _target: completed(
            1, stderr="ImportError: no module named app"
        ),
    )

    with pytest.raises(ReleaseGateError, match="but not with") as failure:
        _run(gate, world, _rollback_scenario())

    assert "ImportError: no module named app" in str(failure.value)


def test_a_failed_upgrade_that_moved_the_revision_fails_the_gate(
    tmp_path: Path,
) -> None:
    def half_applied(
        world: World, database: str, _target: str
    ) -> subprocess.CompletedProcess[str]:
        world.revisions[database] = ("0004_head",)
        return completed(1, stderr='relation "ix_items_name" already exists')

    world, gate = _rollback_world(tmp_path, half_applied)

    with pytest.raises(ReleaseGateError, match="moved .* to \\('0004_head',\\)"):
        _run(gate, world, _rollback_scenario())


def test_a_failed_upgrade_that_left_schema_behind_fails_the_gate_naming_the_rows(
    tmp_path: Path,
) -> None:
    def leaky(
        world: World, database: str, _target: str
    ) -> subprocess.CompletedProcess[str]:
        world.schemas[database] += (("table", "leaked"),)
        return completed(1, stderr='relation "ix_items_name" already exists')

    world, gate = _rollback_world(tmp_path, leaky)

    with pytest.raises(ReleaseGateError, match="left schema changes") as failure:
        _run(gate, world, _rollback_scenario())

    assert "only in after: ('table', 'leaked')" in str(failure.value)


def test_a_failed_upgrade_that_changed_application_state_fails_the_gate(
    tmp_path: Path,
) -> None:
    rows = {"count": 2}

    def deletes_rows(
        _world: World, _database: str, _target: str
    ) -> subprocess.CompletedProcess[str]:
        rows["count"] = 0
        return completed(1, stderr='relation "ix_items_name" already exists')

    world, gate = _rollback_world(tmp_path, deletes_rows)

    with pytest.raises(ReleaseGateError, match="changed application data"):
        _run(gate, world, _rollback_scenario(state=lambda _database: rows["count"]))


def test_revision_after_accepts_only_the_documented_partial_advance(
    tmp_path: Path,
) -> None:
    def partial(
        world: World, database: str, _target: str
    ) -> subprocess.CompletedProcess[str]:
        world.revisions[database] = ("0004_head",)
        world.schemas[database] += (("table", "advanced"),)
        return completed(1, stderr='relation "ix_items_name" already exists')

    world, gate = _rollback_world(tmp_path, partial)
    _run(gate, world, _rollback_scenario(revision_after="0004_head"))

    world, gate = _rollback_world(tmp_path / "second", partial)
    with pytest.raises(ReleaseGateError, match="expected '0003_previous'"):
        _run(gate, world, _rollback_scenario(revision_after="0003_previous"))


def test_a_refused_downgrade_must_be_refused_for_the_stated_reason(
    tmp_path: Path,
) -> None:
    world = World(
        upgrade=migrate_to_target,
        downgrade=lambda _world, _database, _target: completed(
            1, stderr="downgrade refused: rows"
        ),
    )
    gate = WorldGate(_harness(tmp_path, world), world)
    refused = ExpectDowngradeFailure("0003_previous", reason="downgrade refused: rows")
    _run(gate, world, ReleaseScenario("fresh", (Upgrade("head"), refused)))

    world = World(upgrade=migrate_to_target, downgrade=migrate_to_target)
    gate = WorldGate(_harness(tmp_path / "second", world), world)
    with pytest.raises(ReleaseGateError, match="but succeeded"):
        _run(gate, world, ReleaseScenario("fresh", (Upgrade("head"), refused)))


def test_a_failing_upgrade_step_fails_the_gate_with_the_migration_output(
    tmp_path: Path,
) -> None:
    world = World(
        upgrade=lambda _world, _database, _target: completed(
            1,
            stdout="INFO running 0004_head",
            stderr="DivisionByZero: division by zero",
        )
    )
    gate = WorldGate(_harness(tmp_path, world), world)

    with pytest.raises(
        ReleaseGateError, match="alembic upgrade head .* exit code 1"
    ) as failure:
        _run(gate, world, ReleaseScenario("fresh", (Upgrade("head"),)))

    assert "DivisionByZero: division by zero" in str(failure.value)
    assert any(
        "[fresh] alembic upgrade head" in note for note in failure.value.__notes__
    )


def test_assert_revision_resolves_head_and_rejects_any_other_revision(
    tmp_path: Path,
) -> None:
    world = World(upgrade=migrate_to_target)
    gate = WorldGate(_harness(tmp_path, world), world)
    _run(
        gate, world, ReleaseScenario("fresh", (Upgrade("head"), AssertRevision("head")))
    )

    world = World(upgrade=migrate_to_target)
    gate = WorldGate(_harness(tmp_path / "second", world), world)
    with pytest.raises(ReleaseGateError, match="expected '0004_head'"):
        _run(
            gate,
            world,
            ReleaseScenario(
                "fresh", (Upgrade("0003_previous"), AssertRevision("head"))
            ),
        )


def test_same_schema_as_names_the_rows_present_on_one_side(tmp_path: Path) -> None:
    world = World(upgrade=migrate_to_target)
    gate = WorldGate(_harness(tmp_path, world), world)

    def add_index(database: str) -> None:
        world.schemas[database] += (("index", "items", "ix_extra"),)

    with pytest.raises(ReleaseGateError, match="differ") as failure:
        _run(
            gate,
            world,
            ReleaseScenario("fresh", (Upgrade("head"),)),
            ReleaseScenario(
                "previous",
                (
                    Upgrade("head"),
                    Step("add a stray index", add_index),
                    SameSchemaAs("fresh"),
                ),
            ),
        )

    assert f"only in {_database('previous')}: ('index', 'items', 'ix_extra')" in str(
        failure.value
    )


@pytest.mark.parametrize(
    ("scenarios", "message"),
    [
        ((), "at least one scenario"),
        (
            (
                ReleaseScenario("fresh", (Upgrade(),)),
                ReleaseScenario("fresh", (Upgrade(),)),
            ),
            "declared twice",
        ),
        ((ReleaseScenario("legacy", (Upgrade(),)),), "not a purpose"),
        (
            (
                ReleaseScenario("fresh", (SameSchemaAs("previous"),)),
                ReleaseScenario("previous", (Upgrade(),)),
            ),
            "not an earlier scenario",
        ),
    ],
)
def test_an_invalid_plan_is_refused_before_any_database_is_created(
    tmp_path: Path,
    scenarios: tuple[ReleaseScenario, ...],
    message: str,
) -> None:
    world = World(upgrade=migrate_to_target)
    gate = WorldGate(_harness(tmp_path, world), world)

    with pytest.raises(ValueError, match=message):
        _run(gate, world, *scenarios)

    assert world.created == []
    assert world.commands == []


def test_expected_failures_refuse_to_be_declared_without_a_reason() -> None:
    with pytest.raises(ValueError, match="non-empty reason"):
        ExpectUpgradeFailure(reason=" ")
    with pytest.raises(ValueError, match="non-empty reason"):
        ExpectEntrypointFailure(reason="")
    with pytest.raises(ValueError, match="constraint or a reason"):
        ExpectRejected("INSERT INTO items DEFAULT VALUES")
    with pytest.raises(ValueError, match="no steps"):
        ReleaseScenario("fresh", ())


def test_entrypoint_runs_bound_to_the_scenario_database_and_cannot_retarget_it(
    tmp_path: Path,
) -> None:
    seen: list[tuple[str, str]] = []

    def entrypoint(
        _world: World, database: str, command: str
    ) -> subprocess.CompletedProcess[str]:
        seen.append((database, command))
        return completed(0)

    world = World(module=entrypoint)
    gate = WorldGate(_harness(tmp_path, world), world)
    _run(
        gate,
        world,
        ReleaseScenario(
            "fresh",
            (RunEntrypoint(("--migrate-only",), environment={"AUTO_MIGRATE": "0"}),),
        ),
    )

    assert seen == [(_database("fresh"), "scripts.entrypoint --migrate-only")]
    command, options = world.commands[0]
    assert options["env"]["AUTO_MIGRATE"] == "0"
    assert options["env"]["PATH"] == "/usr/bin"
    assert make_url(options["env"]["DATABASE_URL"]).drivername == "postgresql+asyncpg"
    with pytest.raises(ValueError, match="owns DATABASE_URL"):
        gate.run_module(
            _database("fresh"),
            "scripts.entrypoint",
            environment={"DATABASE_URL": "postgresql://postgres:x@production/app"},
        )


def test_an_entrypoint_expected_to_fail_must_fail_for_the_stated_reason(
    tmp_path: Path,
) -> None:
    outcomes = iter(
        (completed(3, stderr="browser session columns are incomplete"), completed(0))
    )
    world = World(module=lambda _world, _database, _command: next(outcomes))
    gate = WorldGate(_harness(tmp_path, world), world)
    step = ExpectEntrypointFailure(
        reason="browser session columns are incomplete",
        arguments=("--migrate-only",),
    )

    _run(gate, world, ReleaseScenario("fresh", (step,)))
    world.created.clear()
    with pytest.raises(ReleaseGateError, match="but succeeded"):
        _run(gate, world, ReleaseScenario("fresh", (step,)))


def test_concurrent_entrypoints_start_every_copy_at_once_on_the_scenario_database(
    tmp_path: Path,
) -> None:
    # Each copy waits here for the other: a runner that started them one
    # after another would break the barrier instead of passing it.
    together = threading.Barrier(3, timeout=10)
    seen: list[tuple[str, str]] = []

    def entrypoint(
        _world: World, database: str, command: str
    ) -> subprocess.CompletedProcess[str]:
        together.wait()
        seen.append((database, command))
        return completed(0)

    world = World(module=entrypoint)
    gate = WorldGate(_harness(tmp_path, world), world)
    step = ConcurrentEntrypoints(
        copies=3, environment={"MIGRATION_CONNECT_ATTEMPTS": "1"}, timeout=30
    )

    report = _run(gate, world, ReleaseScenario("fresh", (step,)))

    assert seen == [(_database("fresh"), "scripts.entrypoint --migrate-only")] * 3
    assert report.steps == (
        ("fresh", "3 x python -m scripts.entrypoint --migrate-only at once"),
    )
    for _command, options in world.commands:
        assert options["timeout"] == 30
        assert options["env"]["MIGRATION_CONNECT_ATTEMPTS"] == "1"
        assert make_url(options["env"]["DATABASE_URL"]).database == _database("fresh")


def test_a_concurrent_copy_that_fails_fails_the_gate_with_its_output(
    tmp_path: Path,
) -> None:
    lock = threading.Lock()
    finished: list[str] = []

    def entrypoint(
        _world: World, database: str, _command: str
    ) -> subprocess.CompletedProcess[str]:
        # The copy that comes second finds the first one's table: what two
        # startups do without the migration lock.
        with lock:
            finished.append(database)
            if len(finished) == 1:
                return completed(0, stdout="migrated")
        return completed(1, stderr='relation "items" already exists')

    world = World(module=entrypoint)
    gate = WorldGate(_harness(tmp_path, world), world)

    with pytest.raises(ReleaseGateError) as caught:
        _run(gate, world, ReleaseScenario("fresh", (ConcurrentEntrypoints(),)))

    message = str(caught.value)
    assert "2 concurrent python -m scripts.entrypoint" in message
    assert "1 failed" in message
    assert 'exited 1:\nrelation "items" already exists' in message
    assert "migrated" not in message
    assert caught.value.__notes__ == [
        "Release gate step failed: [fresh] "
        "2 x python -m scripts.entrypoint --migrate-only at once"
    ]
    assert world.dropped == [_database("fresh")]


def test_a_concurrent_copy_that_hangs_fails_the_gate(tmp_path: Path) -> None:
    def entrypoint(
        _world: World, _database: str, command: str
    ) -> subprocess.CompletedProcess[str]:
        # What subprocess.run raises after killing the copy: its partial
        # output as bytes.
        raise subprocess.TimeoutExpired(
            command, 5, output=b"waiting for the migration lock", stderr=b"still waiting"
        )

    world = World(module=entrypoint)
    gate = WorldGate(_harness(tmp_path, world), world)

    with pytest.raises(ReleaseGateError) as caught:
        _run(
            gate,
            world,
            ReleaseScenario("fresh", (ConcurrentEntrypoints(timeout=5),)),
        )

    message = str(caught.value)
    assert "copy 1 ran past 5 s:\nwaiting for the migration lock\nstill waiting" in message
    assert "copy 2 ran past 5 s" in message


@pytest.mark.parametrize(
    "options",
    [
        {"copies": 1},
        {"copies": True},
        {"timeout": 0},
        {"timeout": -1.0},
        {"timeout": float("inf")},
        {"timeout": float("nan")},
    ],
)
def test_concurrent_entrypoints_refuse_a_plan_that_proves_nothing(
    options: dict[str, Any],
) -> None:
    with pytest.raises(ValueError):
        ConcurrentEntrypoints(**options)


class Diagnostics:
    def __init__(self, constraint_name: str | None) -> None:
        self.constraint_name = constraint_name


class IntegrityError(Exception):
    def __init__(self, message: str, constraint_name: str | None) -> None:
        super().__init__(message)
        self.diag = Diagnostics(constraint_name)


class StatementConnection:
    """A DBAPI connection whose one statement raises *error*, or succeeds."""

    def __init__(self, error: Exception | None) -> None:
        self.error = error
        self.autocommit = True
        self.executed: list[tuple[str, Sequence[object] | None]] = []
        self.rolled_back = False
        self.closed = False

    def cursor(self) -> StatementConnection:
        return self

    def execute(
        self, statement: str, parameters: Sequence[object] | None = None
    ) -> None:
        self.executed.append((statement, parameters))
        if self.error is not None:
            raise self.error

    def fetchall(self) -> list[tuple[object, ...]]:
        return []

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


def _rejection_gate(
    tmp_path: Path, error: Exception | None
) -> tuple[PostgresReleaseGate, StatementConnection]:
    connection = StatementConnection(error)
    world = World()
    harness = _harness(tmp_path, world, connection_factory=lambda _dsn: connection)
    # The statement connection answers no locale probe.
    gate = PostgresReleaseGate(
        harness, report=lambda _line: None, require_unicode_case_folding=False
    )
    return gate, connection


def test_expect_rejected_accepts_only_the_named_constraint_and_never_commits(
    tmp_path: Path,
) -> None:
    database = _database("fresh")
    gate, connection = _rejection_gate(
        tmp_path, IntegrityError("violates check", "ck_items_name_not_empty")
    )
    gate.expect_rejected(
        database,
        "INSERT INTO items (name) VALUES (%s)",
        ("",),
        constraint="ck_items_name_not_empty",
    )
    assert connection.autocommit is False
    assert connection.rolled_back and connection.closed

    gate, _ = _rejection_gate(tmp_path, IntegrityError("violates fk", "fk_items_owner"))
    with pytest.raises(ReleaseGateError, match="rejected by 'fk_items_owner'"):
        gate.expect_rejected(
            database, "INSERT ...", constraint="ck_items_name_not_empty"
        )

    gate, _ = _rejection_gate(tmp_path, Exception('relation "itemz" does not exist'))
    with pytest.raises(ReleaseGateError, match="not by constraint"):
        gate.expect_rejected(
            database, "INSERT INTO itemz ...", constraint="ck_items_name_not_empty"
        )

    gate, connection = _rejection_gate(tmp_path, None)
    with pytest.raises(ReleaseGateError, match="expected to be rejected"):
        gate.expect_rejected(
            database, "INSERT INTO items (name) VALUES ('ok')", reason="violates"
        )
    assert connection.rolled_back


def test_expect_check_failure_requires_the_check_to_reject_for_the_stated_reason(
    tmp_path: Path,
) -> None:
    world = World(upgrade=migrate_to_target)
    gate = WorldGate(_harness(tmp_path, world), world)

    def locale_check(_database: str) -> None:
        raise RuntimeError("database locale differs: builtin")

    _run(
        gate,
        world,
        ReleaseScenario(
            "fresh",
            (
                ExpectCheckFailure(
                    "locale canary", locale_check, reason="locale differs"
                ),
            ),
        ),
    )
    for check, message in (
        (lambda _database: None, "accepted the database"),
        (locale_check, "but not with 'collation differs'"),
    ):
        world.created.clear()
        step = ExpectCheckFailure("canary", check, reason="collation differs")
        with pytest.raises(ReleaseGateError, match=message):
            _run(gate, world, ReleaseScenario("fresh", (step,)))


def test_revisions_resolve_fixtures_by_file_name_parent_and_order(
    tmp_path: Path,
) -> None:
    world = World()
    revisions = ReleaseRevisions.from_harness(_harness(tmp_path, world))

    assert revisions.head == "0004_head"
    assert revisions.previous == "0003_previous"
    assert revisions.by_filename_suffix("_add_items.py") == "a1b2c3d4e5f6"
    assert revisions.parent("a1b2c3d4e5f6") == "0001_base"
    assert revisions.module("a1b2c3d4e5f6").BATCH == 500
    revisions.require_order("0004_head", "a1b2c3d4e5f6", "0001_base")

    with pytest.raises(ReleaseGateError, match="not ordered newest first"):
        revisions.require_order("0001_base", "a1b2c3d4e5f6")
    with pytest.raises(ReleaseGateError, match="exactly one"):
        revisions.by_filename_suffix(".py")
    with pytest.raises(ReleaseGateError, match="no parent"):
        revisions.parent("0001_base")
    with pytest.raises(ReleaseGateError, match="not in the linear history"):
        revisions.ancestor("0099_missing")
    with pytest.raises(ValueError, match="unsafe"):
        revisions.by_filename_suffix("../0004_head.py")


def test_the_standard_harness_requires_database_url_and_the_release_credentials(
    tmp_path: Path,
) -> None:
    _write_alembic_project(tmp_path)
    options: Mapping[str, Any] = {
        "backend_root": tmp_path,
        "namespace": "gate",
        "purposes": ("fresh",),
        "connection_factory": _no_connections,
    }

    with pytest.raises(RuntimeError, match="DATABASE_URL is required"):
        release_gate_harness(**options, environ={})
    with pytest.raises(RuntimeError, match="dedicated release-gate credentials"):
        release_gate_harness(
            **options,
            environ={"DATABASE_URL": "postgresql://app:secret@postgres/postgres"},
        )
    with pytest.raises(RuntimeError, match="unapproved database host"):
        release_gate_harness(
            **options,
            environ={
                "DATABASE_URL": "postgresql://postgres:release-gate@db.prod/postgres"
            },
        )
    with pytest.raises(ValueError, match="iterable of labels"):
        release_gate_harness(
            **{**options, "purposes": "fresh"}, environ={"DATABASE_URL": ADMIN_URL}
        )

    harness = release_gate_harness(
        **options, environ={"DATABASE_URL": ADMIN_URL, "MARK": "1"}
    )
    environment = harness.database_environment(_database("fresh"))
    assert environment["MARK"] == "1"
    assert make_url(environment["DATABASE_URL"]).database == _database("fresh")

    # A second release server next to the one on 5432 needs its port named.
    second = "postgresql://postgres:release-gate@127.0.0.1:5433/postgres"
    with pytest.raises(RuntimeError, match="port"):
        release_gate_harness(**options, environ={"DATABASE_URL": second})
    harness = release_gate_harness(
        **options, environ={"DATABASE_URL": second}, allowed_ports=(5433,)
    )
    assert make_url(harness.dsn(_database("fresh"))).port == 5433
    with pytest.raises(RuntimeError, match="port"):
        release_gate_harness(
            **options, environ={"DATABASE_URL": ADMIN_URL}, allowed_ports=(5433,)
        )
