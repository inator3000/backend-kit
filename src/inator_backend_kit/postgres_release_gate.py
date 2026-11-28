"""Declarative runner for application PostgreSQL release gates.

`PostgresReleaseHarness` owns the database boundary: which server, which
credentials, which disposable names.  This module owns what every application
gate repeated on top of it: resolving the revisions a gate starts from, driving
Alembic and the migration entrypoint, asserting where a database stands, and
proving that a migration which must fail does fail, for the stated reason, and
leaves nothing behind.

Applications keep their fixtures and domain assertions and hand them to the
runner as steps.  Every expectation fails closed: a step that should fail but
succeeds, fails for another reason, or leaves the database changed fails the
gate.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
import math
import os
import re
import subprocess
import sys
import threading
from types import ModuleType
from typing import Protocol, cast

from alembic.script import Script, ScriptDirectory

from .database_locale import (
    RowQuery,
    case_folding_problem,
    case_folding_refusal,
    character_type_problem,
)
from .postgres_release import (
    PostgresConnectionFactory,
    PostgresReleaseHarness,
    PostgresTemporaryDatabasePolicy,
    ProcessRunner,
)


RELEASE_GATE_ADMIN_USERNAME = "postgres"
RELEASE_GATE_ADMIN_PASSWORD = "release-gate"
RELEASE_GATE_HOSTS = frozenset({"postgres", "localhost", "127.0.0.1", "::1"})

_OUTPUT_TAIL_CHARACTERS = 4000
_CONCURRENT_TIMEOUT_SECONDS = 180.0
_DIFFERENCE_ROWS = 20
_VERSION_TABLE = re.compile(r"[a-z_][a-z0-9_]*")
_MODULE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*")

SchemaSignature = tuple[tuple[str, ...], ...]
DatabaseCheck = Callable[[str], None]
DatabaseState = Callable[[str], object]


class ReleaseGateError(RuntimeError):
    """A release-gate expectation did not hold."""


class _QueryCursor(Protocol):
    def execute(
        self,
        query: str,
        parameters: Sequence[object] | None = None,
    ) -> object: ...

    def fetchall(self) -> Sequence[Sequence[object]]: ...

    def close(self) -> None: ...


class _QueryConnection(Protocol):
    autocommit: bool

    def cursor(self) -> _QueryCursor: ...

    def rollback(self) -> None: ...

    def close(self) -> None: ...


def release_gate_harness(
    *,
    backend_root: Path,
    namespace: str,
    purposes: Iterable[str],
    connection_factory: PostgresConnectionFactory,
    environ: Mapping[str, str] | None = None,
    alembic_ini: Path | None = None,
    process_runner: ProcessRunner = subprocess.run,
    allowed_ports: Iterable[int | None] = (None, 5432),
) -> PostgresReleaseHarness:
    """Return the fleet's standard harness for the ``DATABASE_URL`` release server.

    The administrator is ``postgres`` with the release-gate password on one of
    the release hosts; anything else is refused by the harness.  A missing
    ``DATABASE_URL`` is an error rather than a silent local default.
    ``allowed_ports`` names the ports ``DATABASE_URL`` may use, for a second
    release server next to one that already holds 5432.
    """

    source = os.environ if environ is None else environ
    database_url = source.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is required for the PostgreSQL release gate")
    if isinstance(purposes, str):
        raise ValueError("database purposes must be an iterable of labels")
    root = Path(backend_root)
    return PostgresReleaseHarness(
        backend_root=root,
        alembic_ini=root / "alembic.ini" if alembic_ini is None else alembic_ini,
        database_url=database_url,
        database_policy=PostgresTemporaryDatabasePolicy(
            namespace=namespace,
            purposes=frozenset(purposes),
        ),
        admin_username=RELEASE_GATE_ADMIN_USERNAME,
        admin_password=RELEASE_GATE_ADMIN_PASSWORD,
        allowed_hosts=RELEASE_GATE_HOSTS,
        connection_factory=connection_factory,
        process_runner=process_runner,
        base_environment=environ,
        allowed_ports=frozenset(allowed_ports),
    )


@dataclass(frozen=True, slots=True)
class ReleaseRevisions:
    """The linear Alembic history a gate plans its fixtures against."""

    head: str
    history: tuple[str, ...]
    scripts: ScriptDirectory = field(repr=False, compare=False)

    @classmethod
    def from_harness(cls, harness: PostgresReleaseHarness) -> ReleaseRevisions:
        """Resolve the only head and its history, rejecting branched graphs."""

        head = harness.head_revision()
        return cls(
            head=head,
            history=harness.linear_history(head),
            scripts=harness.script_directory(),
        )

    @property
    def previous(self) -> str:
        """The revision directly below head: the release being upgraded from."""

        return self.parent(self.head)

    def ancestor(self, revision: str) -> str:
        """Return *revision* after checking it is head or one of its ancestors."""

        if revision not in self.history:
            raise ReleaseGateError(
                f"Alembic revision {revision!r} is not in the linear history of "
                f"head {self.head}"
            )
        return revision

    def parent(self, revision: str) -> str:
        """Return the single parent of *revision*; the base has none."""

        position = self.history.index(self.ancestor(revision))
        if position + 1 == len(self.history):
            raise ReleaseGateError(
                f"Alembic revision {revision} is the base and has no parent"
            )
        return self.history[position + 1]

    def by_filename_suffix(self, suffix: str) -> str:
        """Return the one ancestor whose migration file name ends in *suffix*.

        Revision identifiers are often random; the file name is the stable
        anchor a fixture can name without copying an identifier.
        """

        if not isinstance(suffix, str) or not suffix or "/" in suffix or "\\" in suffix:
            raise ValueError(f"unsafe Alembic migration filename suffix {suffix!r}")
        matches = sorted(
            script.revision
            for script in self.scripts.walk_revisions()
            if Path(script.path).name.endswith(suffix)
        )
        if len(matches) != 1:
            raise ReleaseGateError(
                f"Expected exactly one Alembic migration ending in {suffix!r}, got {matches}"
            )
        return self.ancestor(matches[0])

    def module(self, revision: str) -> ModuleType:
        """Return the loaded migration module, for constants a fixture must follow."""

        script = self.scripts.get_revision(self.ancestor(revision))
        return cast(Script, script).module

    def require_order(self, *revisions: str) -> None:
        """Fail unless every revision is an ancestor of head, listed newest first."""

        positions = [
            self.history.index(self.ancestor(revision)) for revision in revisions
        ]
        if any(later <= earlier for earlier, later in zip(positions, positions[1:])):
            raise ReleaseGateError(
                f"Alembic revisions {revisions!r} are not ordered newest first below "
                f"head {self.head}"
            )


class ReleaseGateStep(Protocol):
    """One step of a scenario, run against that scenario's database."""

    @property
    def description(self) -> str: ...

    def run(
        self,
        gate: PostgresReleaseGate,
        database: str,
        databases: Mapping[str, str],
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class ReleaseScenario:
    """One disposable database and the ordered steps run against it."""

    purpose: str
    steps: Sequence[ReleaseGateStep]

    def __post_init__(self) -> None:
        if isinstance(self.steps, str | bytes):
            raise ValueError("scenario steps must be a sequence of steps")
        steps = tuple(self.steps)
        if not steps:
            raise ValueError(f"release scenario {self.purpose!r} has no steps")
        object.__setattr__(self, "steps", steps)


@dataclass(frozen=True, slots=True)
class ReleaseGateReport:
    """What a passing gate ran: the head it reached and each step, in order."""

    head: str
    steps: tuple[tuple[str, str], ...]


def _case_folding_refusal(query: RowQuery) -> str | None:
    problem = case_folding_problem(query)
    if problem is None:
        return None
    return case_folding_refusal(problem, "PostgresReleaseGate")


class PostgresReleaseGate:
    """Run release scenarios, each in its own policy-bound disposable database."""

    def __init__(
        self,
        harness: PostgresReleaseHarness,
        *,
        version_table: str = "alembic_version",
        report: Callable[[str], None] = print,
        require_unicode_case_folding: bool = True,
        require_unicode_ctype: bool = False,
    ) -> None:
        """``require_unicode_case_folding`` (True by default since 1.5.0):
        the gate refuses, before its first step, a scenario database that
        folds ASCII letters only, with the sentence the migration runtime
        uses. An application whose lookups and unique indexes do not rely on
        ``lower()`` beyond ASCII may pass False.

        ``require_unicode_ctype`` is for an application that relies on a
        feature classifying characters by the libc ``LC_CTYPE`` (``pg_trgm``):
        the gate then also refuses, at the same point and with the migration
        runtime's sentence, a scenario database whose ``LC_CTYPE`` is ``C``
        or ``POSIX``.
        """
        if (
            not isinstance(version_table, str)
            or _VERSION_TABLE.fullmatch(version_table) is None
        ):
            raise ValueError("version_table must be a lowercase SQL identifier")
        self.harness = harness
        self.version_table = version_table
        self._report = report
        self._require_unicode_case_folding = require_unicode_case_folding
        self._require_unicode_ctype = require_unicode_ctype
        self._revisions: ReleaseRevisions | None = None

    def revisions(self) -> ReleaseRevisions:
        """Return the application's resolved revision history."""

        if self._revisions is None:
            self._revisions = ReleaseRevisions.from_harness(self.harness)
        return self._revisions

    def run(
        self,
        scenarios: Sequence[ReleaseScenario],
        *,
        token: str | None = None,
        create_database: Callable[[str], None] | None = None,
        drop_database: Callable[[str], None] | None = None,
    ) -> ReleaseGateReport:
        """Create every scenario database, run the steps in order, then drop them.

        The first failing step stops the gate; its exception carries a note
        naming the scenario and step.  Databases are removed either way.
        """

        plan = tuple(scenarios)
        _validate_plan(plan, self.harness.database_policy)
        revisions = self.revisions()
        executed: list[tuple[str, str]] = []
        with self.harness.temporary_databases(
            [scenario.purpose for scenario in plan],
            token=token,
            create_database=create_database,
            drop_database=drop_database,
        ) as databases:
            # Before any step: on a server whose default locale is C the
            # gate would otherwise fail much later, in whichever test first
            # looks a non-ASCII value up by another spelling or by trigrams.
            checks = [
                check
                for check, required in (
                    (_case_folding_refusal, self._require_unicode_case_folding),
                    (character_type_problem, self._require_unicode_ctype),
                )
                if required
            ]
            if checks:
                for database in databases.values():
                    with self._query(database) as query:
                        problems = [check(query) for check in checks]
                    for problem in problems:
                        if problem is not None:
                            raise ReleaseGateError(problem)
            for scenario in plan:
                database = databases[scenario.purpose]
                for step in scenario.steps:
                    self._report(
                        f"Release gate [{scenario.purpose}]: {step.description}"
                    )
                    try:
                        step.run(self, database, databases)
                    except Exception as error:
                        error.add_note(
                            f"Release gate step failed: [{scenario.purpose}] {step.description}"
                        )
                        raise
                    executed.append((scenario.purpose, step.description))
        return ReleaseGateReport(head=revisions.head, steps=tuple(executed))

    # Alembic and entrypoint drivers -------------------------------------

    def upgrade(self, database: str, revision: str = "head") -> None:
        """Upgrade *database* to *revision*; failure output is kept in the error."""

        _require_success(
            self.harness.alembic_process(
                database, "upgrade", revision, check=False, capture_output=True
            ),
            f"alembic upgrade {revision} on {database}",
        )

    def downgrade(self, database: str, revision: str) -> None:
        """Downgrade *database* to *revision*."""

        _require_success(
            self.harness.alembic_process(
                database, "downgrade", revision, check=False, capture_output=True
            ),
            f"alembic downgrade {revision} on {database}",
        )

    def check_migrations(self, database: str) -> None:
        """Fail when the models and the migrated schema have drifted."""

        _require_success(
            self.harness.alembic_process(
                database, "check", check=False, capture_output=True
            ),
            f"alembic check on {database}",
        )

    def run_module(
        self,
        database: str,
        module: str,
        *arguments: str,
        environment: Mapping[str, str] | None = None,
        drivername: str = "postgresql+asyncpg",
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run ``python -m module`` from the backend root, bound to *database*.

        ``DATABASE_URL`` always names the validated disposable database and
        cannot be overridden through *environment*.  A *timeout* (seconds)
        kills the process and raises ``subprocess.TimeoutExpired``.
        """

        if not isinstance(module, str) or _MODULE_NAME.fullmatch(module) is None:
            raise ValueError(
                f"module must be a dotted Python module name, got {module!r}"
            )
        overrides = dict(environment or {})
        if "DATABASE_URL" in overrides:
            raise ValueError(
                "the release gate owns DATABASE_URL; it cannot be overridden"
            )
        options: dict[str, object] = {} if timeout is None else {"timeout": timeout}
        return self.harness.process_runner(
            [sys.executable, "-m", module, *arguments],
            cwd=self.harness.backend_root,
            env={
                **self.harness.database_environment(database, drivername=drivername),
                **overrides,
            },
            check=False,
            capture_output=True,
            text=True,
            **options,
        )

    def run_entrypoint(
        self,
        database: str,
        *arguments: str,
        module: str = "scripts.entrypoint",
        environment: Mapping[str, str] | None = None,
        drivername: str = "postgresql+asyncpg",
    ) -> None:
        """Run the application's migration entrypoint and require success."""

        _require_success(
            self.run_module(
                database,
                module,
                *arguments,
                environment=environment,
                drivername=drivername,
            ),
            f"{_module_command(module, arguments)} on {database}",
        )

    def run_entrypoints_concurrently(
        self,
        database: str,
        *arguments: str,
        copies: int = 2,
        module: str = "scripts.entrypoint",
        environment: Mapping[str, str] | None = None,
        drivername: str = "postgresql+asyncpg",
        timeout: float = _CONCURRENT_TIMEOUT_SECONDS,
    ) -> None:
        """Start *copies* of the entrypoint on *database* at once; all must succeed.

        Two replicas, or a restart racing a deploy job, run the migration
        entrypoint side by side.  Each copy must wait for the others on the
        migration lock and then find the database migrated.  A copy that
        fails (a table created twice, a second version row) or runs past
        *timeout* seconds fails the gate with every failing copy's output.

        The copies must exit: pass ``--migrate-only`` to the kit entrypoint,
        which otherwise goes on to serve the application until the timeout
        kills it.  `ConcurrentEntrypoints` passes it by default.
        """

        _require_copies(copies)
        _require_timeout(timeout)
        command = _module_command(module, arguments)
        # The barrier releases every thread together, so the processes start
        # at the same moment instead of one after the other's startup.
        start = threading.Barrier(copies)

        def run_copy(
            _copy: int,
        ) -> subprocess.CompletedProcess[str] | subprocess.TimeoutExpired:
            start.wait(timeout=timeout)
            try:
                return self.run_module(
                    database,
                    module,
                    *arguments,
                    environment=environment,
                    drivername=drivername,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired as hung:
                # A hang is the deadlock case: keep what the copy said last.
                return hung

        with ThreadPoolExecutor(max_workers=copies) as pool:
            results = list(pool.map(run_copy, range(copies)))
        failures = [
            f"copy {number} ran past {timeout:g} s:\n{_tail(_hung_output(result))}"
            if isinstance(result, subprocess.TimeoutExpired)
            else f"copy {number} exited {result.returncode}:\n{_tail(_output(result))}"
            for number, result in enumerate(results, start=1)
            if isinstance(result, subprocess.TimeoutExpired) or result.returncode != 0
        ]
        if failures:
            raise ReleaseGateError(
                f"{copies} concurrent {command} on {database}: "
                f"{len(failures)} failed\n" + "\n".join(failures)
            )

    # Expected failures ---------------------------------------------------

    def expect_upgrade_failure(
        self,
        database: str,
        revision: str = "head",
        *,
        reason: str,
        revision_after: str | None = None,
        state: DatabaseState | None = None,
    ) -> None:
        """Require ``alembic upgrade`` to fail for *reason* and roll back.

        See `expect_process_failure` for what "roll back" is checked against.
        """

        self.expect_process_failure(
            database,
            f"alembic upgrade {revision}",
            lambda: self.harness.alembic_process(
                database, "upgrade", revision, check=False, capture_output=True
            ),
            reason=reason,
            revision_after=revision_after,
            state=state,
        )

    def expect_downgrade_failure(
        self,
        database: str,
        revision: str,
        *,
        reason: str,
        revision_after: str | None = None,
        state: DatabaseState | None = None,
    ) -> None:
        """Require ``alembic downgrade`` to be refused for *reason*, changing nothing."""

        self.expect_process_failure(
            database,
            f"alembic downgrade {revision}",
            lambda: self.harness.alembic_process(
                database, "downgrade", revision, check=False, capture_output=True
            ),
            reason=reason,
            revision_after=revision_after,
            state=state,
        )

    def expect_entrypoint_failure(
        self,
        database: str,
        *arguments: str,
        reason: str,
        module: str = "scripts.entrypoint",
        environment: Mapping[str, str] | None = None,
        drivername: str = "postgresql+asyncpg",
        revision_after: str | None = None,
        state: DatabaseState | None = None,
    ) -> None:
        """Require the migration entrypoint to fail for *reason* and change nothing."""

        self.expect_process_failure(
            database,
            _module_command(module, arguments),
            lambda: self.run_module(
                database,
                module,
                *arguments,
                environment=environment,
                drivername=drivername,
            ),
            reason=reason,
            revision_after=revision_after,
            state=state,
        )

    def expect_process_failure(
        self,
        database: str,
        label: str,
        run: Callable[[], subprocess.CompletedProcess[str]],
        *,
        reason: str,
        revision_after: str | None = None,
        state: DatabaseState | None = None,
    ) -> None:
        """Require *run* to exit non-zero with *reason* in its output.

        By default the database must be exactly as it was before the attempt:
        the same Alembic revision and the same schema signature.  Pass
        *revision_after* when a partial advance is the documented outcome; the
        revision must then equal it and the schema is not compared.  *state*
        reads application data before and after; the two reads must be equal.
        """

        _require_reason(reason)
        revisions_before = self.current_revisions(database)
        schema_before = (
            self.schema_signature(database) if revision_after is None else None
        )
        state_before = state(database) if state is not None else None

        result = run()
        output = _output(result)
        if result.returncode == 0:
            raise ReleaseGateError(
                f"{label} on {database} was expected to fail with {reason!r} but succeeded"
            )
        if reason not in output:
            raise ReleaseGateError(
                f"{label} on {database} failed, but not with {reason!r}:\n{_tail(output)}"
            )

        if revision_after is None:
            revisions_after = self.current_revisions(database)
            if revisions_after != revisions_before:
                raise ReleaseGateError(
                    f"Failed {label} moved {database} from Alembic revision "
                    f"{revisions_before!r} to {revisions_after!r}"
                )
            difference = describe_schema_difference(
                cast(SchemaSignature, schema_before),
                self.schema_signature(database),
                "before",
                "after",
            )
            if difference:
                raise ReleaseGateError(
                    f"Failed {label} left schema changes in {database}:\n{difference}"
                )
        else:
            self.assert_revision(database, revision_after)
        if state is not None and state(database) != state_before:
            raise ReleaseGateError(
                f"Failed {label} changed application data in {database}"
            )

    def expect_rejected(
        self,
        database: str,
        statement: str,
        parameters: Sequence[object] = (),
        *,
        constraint: str | None = None,
        reason: str | None = None,
    ) -> None:
        """Require PostgreSQL to reject *statement*; it is never committed.

        *constraint* names the constraint that must reject it; *reason* is a
        substring of the error.  At least one is required, so an unrelated error
        (a typo, a missing table) cannot satisfy the expectation.
        """

        if not constraint and not reason:
            raise ValueError(
                "expect_rejected needs the rejecting constraint or a reason"
            )
        connection = self._connect(database, autocommit=False)
        try:
            cursor = connection.cursor()
            try:
                cursor.execute(statement, tuple(parameters) or None)
            except Exception as error:
                rejected_by = _constraint_name(error)
                if constraint is not None and rejected_by != constraint:
                    raise ReleaseGateError(
                        f"Statement on {database} was rejected by {rejected_by!r}, "
                        f"not by constraint {constraint!r}: {error}"
                    ) from error
                if reason is not None and reason not in str(error):
                    raise ReleaseGateError(
                        f"Statement on {database} was rejected, but not with {reason!r}: {error}"
                    ) from error
                return
            finally:
                _close_quietly(cursor)
            expected = constraint if constraint is not None else reason
            raise ReleaseGateError(
                f"Statement on {database} was expected to be rejected ({expected!r}) "
                "but succeeded"
            )
        finally:
            try:
                connection.rollback()
            finally:
                connection.close()

    # Database reads ------------------------------------------------------

    def current_revisions(self, database: str) -> tuple[str, ...]:
        """Return the revisions recorded in the version table, sorted.

        An empty tuple means the database has never been migrated.
        """

        with self._query(database) as query:
            exists = query("SELECT to_regclass(%s) IS NOT NULL", (self.version_table,))
            if exists != [(True,)]:
                return ()
            rows = query(f'SELECT version_num FROM "{self.version_table}"')
        return tuple(sorted(str(row[0]) for row in rows))

    def assert_revision(self, database: str, revision: str = "head") -> None:
        """Fail unless *database* records exactly *revision* (``"head"`` resolves)."""

        expected = self.revisions().head if revision == "head" else revision
        actual = self.current_revisions(database)
        if actual != (expected,):
            raise ReleaseGateError(
                f"{database} is at Alembic revision {actual!r}, expected {expected!r}"
            )

    def schema_signature(self, database: str) -> SchemaSignature:
        """Return the database's schema objects, as sorted text rows.

        Every schema but the catalogs, each with its privileges; relations
        with their kind, persistence (UNLOGGED), row-level security,
        partition key and bounds, privileges and storage options; columns
        (position, type, nullability, default, identity, generation,
        collation, column privileges) of tables, views and composite types;
        constraints, domain CHECKs included, with whether they are validated;
        indexes with whether they are valid and ready (a failed ``CREATE
        INDEX CONCURRENTLY`` leaves one that enforces nothing); triggers with
        whether they are enabled; row-level security policies; view and
        materialized view queries; functions with their privileges; enum and
        domain types; sequences; installed extensions and their versions.

        Not compared: object ownership, comments, default privileges, column
        statistics and storage settings, tablespaces, publications and
        subscriptions, event triggers, roles themselves, and data.
        """

        rows: list[tuple[str, ...]] = []
        with self._query(database) as query:
            for statement in _SCHEMA_QUERIES:
                rows.extend(
                    tuple("" if value is None else str(value) for value in row)
                    for row in query(statement)
                )
        return tuple(sorted(rows))

    def assert_same_schema(self, database: str, other: str) -> None:
        """Fail when two databases' schema signatures differ, listing the rows."""

        difference = describe_schema_difference(
            self.schema_signature(other),
            self.schema_signature(database),
            other,
            database,
        )
        if difference:
            raise ReleaseGateError(
                f"Schemas of {other} and {database} differ:\n{difference}"
            )

    @contextmanager
    def _query(
        self,
        database: str,
    ) -> Iterator[Callable[..., list[tuple[object, ...]]]]:
        connection = self._connect(database, autocommit=True)
        try:
            cursor = connection.cursor()
            try:

                def query(
                    statement: str,
                    parameters: Sequence[object] | None = None,
                ) -> list[tuple[object, ...]]:
                    cursor.execute(statement, parameters)
                    return [tuple(row) for row in cursor.fetchall()]

                yield query
            finally:
                _close_quietly(cursor)
        finally:
            connection.close()

    def _connect(self, database: str, *, autocommit: bool) -> _QueryConnection:
        connection = cast(
            _QueryConnection,
            self.harness.connection_factory(self.harness.dsn(database)),
        )
        try:
            connection.autocommit = autocommit
        except BaseException:
            connection.close()
            raise
        return connection


# Steps -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Step:
    """An application fixture or assertion: ``action(database_name)``."""

    description: str
    action: DatabaseCheck

    def run(
        self, gate: PostgresReleaseGate, database: str, databases: Mapping[str, str]
    ) -> None:
        self.action(database)


@dataclass(frozen=True, slots=True)
class Upgrade:
    revision: str = "head"

    @property
    def description(self) -> str:
        return f"alembic upgrade {self.revision}"

    def run(
        self, gate: PostgresReleaseGate, database: str, databases: Mapping[str, str]
    ) -> None:
        gate.upgrade(database, self.revision)


@dataclass(frozen=True, slots=True)
class Downgrade:
    revision: str

    @property
    def description(self) -> str:
        return f"alembic downgrade {self.revision}"

    def run(
        self, gate: PostgresReleaseGate, database: str, databases: Mapping[str, str]
    ) -> None:
        gate.downgrade(database, self.revision)


@dataclass(frozen=True, slots=True)
class CheckMigrations:
    @property
    def description(self) -> str:
        return "alembic check"

    def run(
        self, gate: PostgresReleaseGate, database: str, databases: Mapping[str, str]
    ) -> None:
        gate.check_migrations(database)


@dataclass(frozen=True, slots=True)
class AssertRevision:
    revision: str = "head"

    @property
    def description(self) -> str:
        return f"database is at {self.revision}"

    def run(
        self, gate: PostgresReleaseGate, database: str, databases: Mapping[str, str]
    ) -> None:
        gate.assert_revision(database, self.revision)


@dataclass(frozen=True, slots=True)
class RunEntrypoint:
    arguments: tuple[str, ...] = ()
    module: str = "scripts.entrypoint"
    environment: Mapping[str, str] | None = None
    drivername: str = "postgresql+asyncpg"

    @property
    def description(self) -> str:
        return _module_command(self.module, self.arguments)

    def run(
        self, gate: PostgresReleaseGate, database: str, databases: Mapping[str, str]
    ) -> None:
        gate.run_entrypoint(
            database,
            *self.arguments,
            module=self.module,
            environment=self.environment,
            drivername=self.drivername,
        )


@dataclass(frozen=True, slots=True)
class ConcurrentEntrypoints:
    """*copies* of the migration entrypoint, started at once, must all succeed.

    Proves that concurrent startups serialise on the migration lock instead
    of racing each other into a half-migrated database.  Run it on an empty
    database, where the race is widest.
    """

    copies: int = 2
    # The copies must exit: without --migrate-only the kit entrypoint goes on
    # to serve the application.
    arguments: tuple[str, ...] = ("--migrate-only",)
    module: str = "scripts.entrypoint"
    environment: Mapping[str, str] | None = None
    drivername: str = "postgresql+asyncpg"
    timeout: float = _CONCURRENT_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        _require_copies(self.copies)
        _require_timeout(self.timeout)

    @property
    def description(self) -> str:
        command = _module_command(self.module, self.arguments)
        return f"{self.copies} x {command} at once"

    def run(
        self, gate: PostgresReleaseGate, database: str, databases: Mapping[str, str]
    ) -> None:
        gate.run_entrypoints_concurrently(
            database,
            *self.arguments,
            copies=self.copies,
            module=self.module,
            environment=self.environment,
            drivername=self.drivername,
            timeout=self.timeout,
        )


@dataclass(frozen=True, slots=True)
class ExpectUpgradeFailure:
    """The upgrade must fail with *reason* and leave the database as it was."""

    reason: str
    revision: str = "head"
    revision_after: str | None = None
    state: DatabaseState | None = None

    def __post_init__(self) -> None:
        _require_reason(self.reason)

    @property
    def description(self) -> str:
        return f"alembic upgrade {self.revision} fails with {self.reason!r}"

    def run(
        self, gate: PostgresReleaseGate, database: str, databases: Mapping[str, str]
    ) -> None:
        gate.expect_upgrade_failure(
            database,
            self.revision,
            reason=self.reason,
            revision_after=self.revision_after,
            state=self.state,
        )


@dataclass(frozen=True, slots=True)
class ExpectDowngradeFailure:
    """The downgrade must be refused with *reason* and change nothing."""

    revision: str
    reason: str
    revision_after: str | None = None
    state: DatabaseState | None = None

    def __post_init__(self) -> None:
        _require_reason(self.reason)

    @property
    def description(self) -> str:
        return f"alembic downgrade {self.revision} fails with {self.reason!r}"

    def run(
        self, gate: PostgresReleaseGate, database: str, databases: Mapping[str, str]
    ) -> None:
        gate.expect_downgrade_failure(
            database,
            self.revision,
            reason=self.reason,
            revision_after=self.revision_after,
            state=self.state,
        )


@dataclass(frozen=True, slots=True)
class ExpectEntrypointFailure:
    """The migration entrypoint must fail with *reason* and change nothing."""

    reason: str
    arguments: tuple[str, ...] = ()
    module: str = "scripts.entrypoint"
    environment: Mapping[str, str] | None = None
    drivername: str = "postgresql+asyncpg"
    revision_after: str | None = None
    state: DatabaseState | None = None

    def __post_init__(self) -> None:
        _require_reason(self.reason)

    @property
    def description(self) -> str:
        command = _module_command(self.module, self.arguments)
        return f"{command} fails with {self.reason!r}"

    def run(
        self, gate: PostgresReleaseGate, database: str, databases: Mapping[str, str]
    ) -> None:
        gate.expect_entrypoint_failure(
            database,
            *self.arguments,
            reason=self.reason,
            module=self.module,
            environment=self.environment,
            drivername=self.drivername,
            revision_after=self.revision_after,
            state=self.state,
        )


@dataclass(frozen=True, slots=True)
class ExpectRejected:
    """PostgreSQL must reject the statement (an invariant violation); never committed."""

    statement: str
    parameters: tuple[object, ...] = ()
    constraint: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if not self.constraint and not self.reason:
            raise ValueError(
                "ExpectRejected needs the rejecting constraint or a reason"
            )

    @property
    def description(self) -> str:
        if self.constraint is not None:
            return f"constraint {self.constraint} rejects the fixture"
        return f"statement is rejected with {self.reason!r}"

    def run(
        self, gate: PostgresReleaseGate, database: str, databases: Mapping[str, str]
    ) -> None:
        gate.expect_rejected(
            database,
            self.statement,
            self.parameters,
            constraint=self.constraint,
            reason=self.reason,
        )


@dataclass(frozen=True, slots=True)
class ExpectCheckFailure:
    """An application check must reject the database, with *reason* in its error.

    Use it for canaries: corrupt something on purpose and prove the check that
    guards it notices.
    """

    description: str
    check: DatabaseCheck
    reason: str
    raises: type[Exception] = Exception

    def __post_init__(self) -> None:
        _require_reason(self.reason)

    def run(
        self, gate: PostgresReleaseGate, database: str, databases: Mapping[str, str]
    ) -> None:
        try:
            self.check(database)
        except self.raises as error:
            if self.reason not in str(error):
                raise ReleaseGateError(
                    f"{self.description}: check failed, but not with {self.reason!r}: {error}"
                ) from error
            return
        raise ReleaseGateError(f"{self.description}: check accepted the database")


@dataclass(frozen=True, slots=True)
class SameSchemaAs:
    """This database's schema must equal an earlier scenario's."""

    purpose: str

    @property
    def description(self) -> str:
        return f"schema matches {self.purpose}"

    def run(
        self, gate: PostgresReleaseGate, database: str, databases: Mapping[str, str]
    ) -> None:
        gate.assert_same_schema(database, databases[self.purpose])


# Helpers ---------------------------------------------------------------


def describe_schema_difference(
    left: SchemaSignature,
    right: SchemaSignature,
    left_label: str,
    right_label: str,
) -> str:
    """Return the rows present on only one side, or an empty string when equal."""

    left_rows, right_rows = set(left), set(right)
    lines = [f"only in {left_label}: {row!r}" for row in sorted(left_rows - right_rows)]
    lines += [
        f"only in {right_label}: {row!r}" for row in sorted(right_rows - left_rows)
    ]
    if len(lines) > _DIFFERENCE_ROWS:
        hidden = len(lines) - _DIFFERENCE_ROWS
        lines = [*lines[:_DIFFERENCE_ROWS], f"... and {hidden} more"]
    return "\n".join(lines)


def _validate_plan(
    plan: tuple[ReleaseScenario, ...],
    policy: PostgresTemporaryDatabasePolicy,
) -> None:
    if not plan:
        raise ValueError("a release gate needs at least one scenario")
    seen: set[str] = set()
    for scenario in plan:
        if not isinstance(scenario, ReleaseScenario):
            raise TypeError(f"expected a ReleaseScenario, got {scenario!r}")
        if scenario.purpose in seen:
            raise ValueError(f"release scenario {scenario.purpose!r} is declared twice")
        if scenario.purpose not in policy.purposes:
            raise ValueError(
                f"release scenario {scenario.purpose!r} is not a purpose of the "
                f"{policy.namespace!r} database policy"
            )
        for step in scenario.steps:
            if isinstance(step, SameSchemaAs) and step.purpose not in seen:
                raise ValueError(
                    f"scenario {scenario.purpose!r} compares with {step.purpose!r}, "
                    "which is not an earlier scenario"
                )
        seen.add(scenario.purpose)


def _require_reason(reason: str) -> None:
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError(
            "an expected failure needs a non-empty reason, so that a failure for "
            "another cause cannot pass the gate"
        )


def _require_copies(copies: int) -> None:
    if type(copies) is not int or copies < 2:
        raise ValueError("concurrent entrypoints need at least two copies")


def _require_timeout(timeout: float) -> None:
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int | float)
        or not 0 < timeout < math.inf
    ):
        raise ValueError("timeout must be a positive, finite number of seconds")


def _require_success(result: subprocess.CompletedProcess[str], label: str) -> None:
    if result.returncode != 0:
        raise ReleaseGateError(
            f"{label} failed with exit code {result.returncode}:\n{_tail(_output(result))}"
        )


def _module_command(module: str, arguments: Sequence[str]) -> str:
    return " ".join(("python", "-m", module, *arguments))


def _output(result: subprocess.CompletedProcess[str]) -> str:
    return f"{result.stdout or ''}\n{result.stderr or ''}"


def _hung_output(hung: subprocess.TimeoutExpired) -> str:
    # The partial output of a killed process is bytes, even with text=True.
    parts = (hung.stdout, hung.stderr)
    return "\n".join(
        part.decode(errors="replace") if isinstance(part, bytes) else part or ""
        for part in parts
    )


def _tail(output: str) -> str:
    return output.strip()[-_OUTPUT_TAIL_CHARACTERS:]


def _constraint_name(error: BaseException) -> str | None:
    diagnostics = getattr(error, "diag", None)
    name = getattr(diagnostics, "constraint_name", None)
    if name is None:
        name = getattr(error, "constraint_name", None)
    return name if isinstance(name, str) else None


def _close_quietly(cursor: _QueryCursor) -> None:
    try:
        cursor.close()
    except Exception:
        pass


# Every schema an application can create objects in: not the catalogs, the
# information schema, TOAST or other sessions' temporary schemas.
_USER_SCHEMA = "n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'"


def _named(name: str, schema: str = "n.nspname") -> str:
    # An object of the current schema keeps its bare name; one elsewhere
    # is named schema.name.
    return f"CASE WHEN {schema} = current_schema() THEN {name} ELSE {schema} || '.' || {name} END"


_SCHEMA_QUERIES = (
    f"""
    SELECT 'schema', n.nspname, coalesce(n.nspacl::text, '')
    FROM pg_namespace n
    WHERE {_USER_SCHEMA}
    """,
    f"""
    SELECT 'relation', {_named("c.relname")}, c.relkind::text,
           c.relpersistence::text, c.relrowsecurity::text,
           c.relforcerowsecurity::text,
           coalesce(pg_get_partkeydef(c.oid), ''),
           coalesce(pg_get_expr(c.relpartbound, c.oid), ''),
           coalesce(c.relacl::text, ''), coalesce(c.reloptions::text, '')
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE {_USER_SCHEMA}
      AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S', 'c')
    """,
    f"""
    -- The column's place among the live ones, not attnum: an upgraded database
    -- keeps the slot of every dropped column, a fresh install never had it.
    SELECT 'column', {_named("c.relname")}, c.relkind::text,
           (row_number() OVER (PARTITION BY a.attrelid ORDER BY a.attnum))::text,
           a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull::text,
           coalesce(pg_get_expr(d.adbin, d.adrelid), ''), a.attidentity::text,
           a.attgenerated::text, coalesce(co.collname, ''),
           coalesce(a.attacl::text, '')
    FROM pg_attribute a
    JOIN pg_class c ON c.oid = a.attrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
    LEFT JOIN pg_collation co
      ON co.oid = a.attcollation AND a.attcollation <> 0
     AND a.attcollation <> (SELECT typcollation FROM pg_type WHERE oid = a.atttypid)
    WHERE {_USER_SCHEMA}
      AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'c')
      AND a.attnum > 0
      AND NOT a.attisdropped
    """,
    f"""
    SELECT 'constraint', {_named("coalesce(c.relname, t.typname, '')")},
           con.conname, con.contype::text, pg_get_constraintdef(con.oid, true),
           con.convalidated::text
    FROM pg_constraint con
    JOIN pg_namespace n ON n.oid = con.connamespace
    LEFT JOIN pg_class c ON c.oid = con.conrelid
    LEFT JOIN pg_type t ON t.oid = con.contypid
    WHERE {_USER_SCHEMA}
    """,
    f"""
    SELECT 'index', {_named("t.relname")}, i.relname, pg_get_indexdef(i.oid),
           x.indisvalid::text, x.indisready::text
    FROM pg_index x
    JOIN pg_class i ON i.oid = x.indexrelid
    JOIN pg_class t ON t.oid = x.indrelid
    JOIN pg_namespace n ON n.oid = i.relnamespace
    WHERE {_USER_SCHEMA}
    """,
    f"""
    SELECT 'trigger', {_named("c.relname")}, t.tgname,
           pg_get_triggerdef(t.oid, true), t.tgenabled::text
    FROM pg_trigger t
    JOIN pg_class c ON c.oid = t.tgrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE {_USER_SCHEMA}
      AND NOT t.tgisinternal
    """,
    f"""
    SELECT 'policy', {_named("c.relname")}, p.polname, p.polcmd::text,
           p.polpermissive::text,
           coalesce((SELECT string_agg(
               CASE WHEN r = 0 THEN 'public' ELSE pg_get_userbyid(r)::text END,
               ',' ORDER BY 1) FROM unnest(p.polroles) AS r), ''),
           coalesce(pg_get_expr(p.polqual, p.polrelid), ''),
           coalesce(pg_get_expr(p.polwithcheck, p.polrelid), '')
    FROM pg_policy p
    JOIN pg_class c ON c.oid = p.polrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE {_USER_SCHEMA}
    """,
    f"""
    SELECT 'view', {_named("c.relname")}, c.relkind::text, pg_get_viewdef(c.oid)
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE {_USER_SCHEMA}
      AND c.relkind IN ('v', 'm')
    """,
    f"""
    SELECT 'function', {_named("p.proname")},
           pg_get_function_identity_arguments(p.oid), pg_get_functiondef(p.oid),
           coalesce(p.proacl::text, '')
    FROM pg_proc p
    JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE {_USER_SCHEMA}
      AND p.prokind IN ('f', 'p')
    """,
    f"""
    SELECT 'enum', {_named("t.typname")},
           string_agg(e.enumlabel, ',' ORDER BY e.enumsortorder)
    FROM pg_type t
    JOIN pg_namespace n ON n.oid = t.typnamespace
    JOIN pg_enum e ON e.enumtypid = t.oid
    WHERE {_USER_SCHEMA}
    GROUP BY n.nspname, t.typname
    """,
    f"""
    SELECT 'domain', {_named("t.typname")}, format_type(t.typbasetype, t.typtypmod),
           t.typnotnull::text, coalesce(t.typdefault, '')
    FROM pg_type t
    JOIN pg_namespace n ON n.oid = t.typnamespace
    WHERE {_USER_SCHEMA}
      AND t.typtype = 'd'
    """,
    f"""
    SELECT 'sequence', {_named("s.sequencename")}, s.data_type::text,
           s.start_value::text, s.increment_by::text, s.min_value::text,
           s.max_value::text, s.cycle::text
    FROM pg_sequences s
    JOIN pg_namespace n ON n.nspname = s.schemaname
    WHERE {_USER_SCHEMA}
    """,
    """
    SELECT 'extension', e.extname, e.extversion, n.nspname
    FROM pg_extension e
    JOIN pg_namespace n ON n.oid = e.extnamespace
    """,
)


__all__ = [
    "AssertRevision",
    "CheckMigrations",
    "Downgrade",
    "ExpectCheckFailure",
    "ExpectDowngradeFailure",
    "ExpectEntrypointFailure",
    "ExpectRejected",
    "ExpectUpgradeFailure",
    "PostgresReleaseGate",
    "RELEASE_GATE_ADMIN_PASSWORD",
    "RELEASE_GATE_ADMIN_USERNAME",
    "RELEASE_GATE_HOSTS",
    "ReleaseGateError",
    "ReleaseGateReport",
    "ReleaseGateStep",
    "ReleaseRevisions",
    "ReleaseScenario",
    "RunEntrypoint",
    "SameSchemaAs",
    "SchemaSignature",
    "Step",
    "Upgrade",
    "describe_schema_difference",
    "release_gate_harness",
]
