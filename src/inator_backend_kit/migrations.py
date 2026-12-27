"""Safe Alembic runtime primitives for application entrypoints.

Applications keep ownership of migration scripts and domain-specific schema
validators.  This module owns the repeated orchestration contract: strict
startup configuration, connectivity-only retry, one-shot transactional
upgrades, a stable PostgreSQL advisory lock, and read-only revision preflight.
"""

from __future__ import annotations

import argparse
import hashlib
import math
import os
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.engine import Connection, URL, make_url
from sqlalchemy.exc import OperationalError
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from ._refused_rows import hide_refused_rows
from .database import ssl_mode_option
from .database_locale import (
    case_folding_refusal,
    unicode_case_folding_problem,
    unicode_character_type_problem,
)
from .readiness import NotReady, ReadinessCheck


_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
# How long one migration statement waits for a table lock once the advisory
# lock is held. A deploy behind a long transaction fails fast and is retried
# instead of queueing that table's queries for the advisory-lock timeout.
DEFAULT_STATEMENT_LOCK_TIMEOUT_SECONDS = 10


HeadSchemaValidator = Callable[[Connection, str], None]
PreflightValidator = Callable[[Connection, "MigrationPreflightContext"], None]
ApplicationStarter = Callable[[str, int], None]
RetryReporter = Callable[[int, int, float], None]
LogWriter = Callable[[str], None]


class MigrationOperation(StrEnum):
    """Operation selected by :func:`run_migration_entrypoint`."""

    START_APPLICATION = "start-application"
    MIGRATE_ONLY = "migrate-only"
    PREFLIGHT = "migration-preflight"


@dataclass(frozen=True, slots=True)
class MigrationRuntimeConfig:
    """Configuration shared by startup, one-shot and preflight operations."""

    app_namespace: str
    database_url: str | URL
    alembic_ini_path: str | Path
    connect_attempts: int = 30
    connect_interval_seconds: float = 2.0
    advisory_lock_timeout_seconds: int = 300
    # None: every statement inherits the advisory-lock timeout.
    statement_lock_timeout_seconds: int | None = (
        DEFAULT_STATEMENT_LOCK_TIMEOUT_SECONDS
    )

    def __post_init__(self) -> None:
        _validated_app_namespace(self.app_namespace)
        if (
            isinstance(self.connect_attempts, bool)
            or not isinstance(self.connect_attempts, int)
            or self.connect_attempts < 1
        ):
            raise ValueError("connect_attempts must be at least 1")
        if (
            isinstance(self.connect_interval_seconds, bool)
            or not isinstance(self.connect_interval_seconds, (int, float))
            or not math.isfinite(self.connect_interval_seconds)
            or self.connect_interval_seconds < 0
        ):
            raise ValueError("connect_interval_seconds must be non-negative")
        if (
            isinstance(self.advisory_lock_timeout_seconds, bool)
            or not isinstance(self.advisory_lock_timeout_seconds, int)
            or self.advisory_lock_timeout_seconds < 1
        ):
            raise ValueError("advisory_lock_timeout_seconds must be at least 1")
        if self.statement_lock_timeout_seconds is not None and (
            isinstance(self.statement_lock_timeout_seconds, bool)
            or not isinstance(self.statement_lock_timeout_seconds, int)
            or self.statement_lock_timeout_seconds < 1
        ):
            raise ValueError(
                "statement_lock_timeout_seconds must be at least 1, or None"
            )

    @classmethod
    def from_env(
        cls,
        *,
        app_namespace: str,
        database_url: str | URL,
        alembic_ini_path: str | Path,
        environ: Mapping[str, str] | None = None,
    ) -> MigrationRuntimeConfig:
        """Build runtime tuning from the standard migration environment."""

        source = os.environ if environ is None else environ
        return cls(
            app_namespace=app_namespace,
            database_url=database_url,
            alembic_ini_path=alembic_ini_path,
            connect_attempts=_positive_int_setting(
                source,
                "MIGRATION_CONNECT_ATTEMPTS",
                30,
            ),
            connect_interval_seconds=_nonnegative_float_setting(
                source,
                "MIGRATION_CONNECT_INTERVAL_SECONDS",
                2.0,
            ),
            advisory_lock_timeout_seconds=_positive_int_setting(
                source,
                "MIGRATION_LOCK_TIMEOUT_SECONDS",
                300,
            ),
            statement_lock_timeout_seconds=_statement_lock_timeout_setting(source),
        )


@dataclass(frozen=True, slots=True)
class MigrationPreflightContext:
    """Read-only description of the database revision being deployed from."""

    head_revision: str
    current_revision: str | None
    table_names: frozenset[str]

    @property
    def is_empty(self) -> bool:
        return not self.table_names

    @property
    def is_unstamped(self) -> bool:
        return bool(self.table_names) and self.current_revision is None

    @property
    def is_at_head(self) -> bool:
        return self.current_revision == self.head_revision

    def summary(self) -> str:
        """Return a stable human-readable status for entrypoint logs."""

        if self.is_empty:
            return "Migration preflight: empty database"
        if self.is_unstamped:
            return "Migration preflight: unstamped database accepted"
        return f"Migration preflight: {self.current_revision} -> {self.head_revision}"


def parse_auto_migrate(value: str | None) -> bool:
    """Parse ``AUTO_MIGRATE`` strictly, defaulting an unset value to enabled."""

    if value is None:
        return True
    normalized = value.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise RuntimeError("AUTO_MIGRATE must be one of 1/0, true/false, yes/no, or on/off")


def auto_migrate_enabled(
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Resolve startup migration behavior from an environment mapping."""

    source = os.environ if environ is None else environ
    return parse_auto_migrate(source.get("AUTO_MIGRATE"))


def resolve_sync_database_url(database_url: str | URL) -> URL:
    """Resolve the synchronous driver used by Alembic release operations.

    The kit deliberately does not install a PostgreSQL DBAPI driver. Consumer
    applications retain that dependency and currently standardize on
    ``psycopg2``. SQLite uses Python's built-in ``pysqlite`` driver.
    """

    url = make_url(database_url)
    backend = url.get_backend_name()
    if backend == "postgresql":
        if url.get_driver_name() == "asyncpg":
            url = _libpq_query(url)
        return url.set(drivername="postgresql+psycopg2")
    if backend == "sqlite":
        return url.set(drivername="sqlite+pysqlite")
    raise RuntimeError(f"Unsupported database backend: {backend}")


# asyncpg connect options with no libpq meaning: they tune the app engine's
# statement cache and command timeout, which a migration does not need.
_ASYNCPG_ONLY_OPTIONS = frozenset(
    {
        "prepared_statement_cache_size",
        "statement_cache_size",
        "max_cached_statement_lifetime",
        "max_cacheable_statement_size",
        "command_timeout",
    }
)


def _libpq_connect_timeout(timeout: object) -> str:
    try:
        seconds = float(timeout) if isinstance(timeout, str) else math.nan
    except ValueError:
        seconds = math.nan
    if not (math.isfinite(seconds) and seconds > 0):
        raise RuntimeError(
            "DATABASE_URL option timeout must be a positive number of seconds"
        )
    return str(max(1, math.ceil(seconds)))


def _libpq_query(url: URL) -> URL:
    """The asyncpg URL's options as libpq (psycopg2) spells them.

    ``?ssl=require`` and ``?prepared_statement_cache_size=0`` (the PgBouncer
    setting) work for the app engine; psycopg2 refused both with ``invalid
    dsn`` and every migration failed. ``ssl`` is libpq's ``sslmode``,
    refused when the URL has both and they differ, ``timeout`` its
    ``connect_timeout`` (rounded up to whole seconds, which
    is all libpq takes), and the options only asyncpg knows are dropped.
    """

    query = dict(url.query)
    for name in _ASYNCPG_ONLY_OPTIONS:
        query.pop(name, None)
    timeout = query.pop("timeout", None)
    if timeout is not None:
        query.setdefault("connect_timeout", _libpq_connect_timeout(timeout))
    try:
        mode = ssl_mode_option(query)
    except ValueError as error:
        raise RuntimeError(str(error)) from None
    query.pop("ssl", None)
    if mode is not None:
        query["sslmode"] = mode
    return url.set(query=query)


def migration_advisory_lock_id(app_namespace: str) -> int:
    """Return a stable signed 64-bit PostgreSQL advisory-lock identifier."""

    namespace = _validated_app_namespace(app_namespace)
    digest = hashlib.sha256(f"{namespace}:alembic".encode()).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


def _validated_app_namespace(app_namespace: str) -> str:
    if not isinstance(app_namespace, str) or not app_namespace:
        raise ValueError("app_namespace must be a non-empty string")
    if app_namespace != app_namespace.strip():
        raise ValueError("app_namespace must not have surrounding whitespace")
    if any(ord(character) < 32 or ord(character) == 127 for character in app_namespace):
        raise ValueError("app_namespace must not contain control characters")
    return app_namespace


def _statement_lock_timeout_setting(environ: Mapping[str, str]) -> int | None:
    name = "MIGRATION_STATEMENT_LOCK_TIMEOUT_SECONDS"
    raw = environ.get(name, "")
    if not raw:
        return DEFAULT_STATEMENT_LOCK_TIMEOUT_SECONDS
    if raw == "off":
        return None
    try:
        value = int(raw)
    except ValueError as error:
        raise RuntimeError(f"{name} must be a positive integer or off") from error
    if value < 1:
        raise RuntimeError(f"{name} must be a positive integer or off")
    return value


def _positive_int_setting(
    environ: Mapping[str, str],
    name: str,
    default: int,
) -> int:
    raw = environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError as error:
        raise RuntimeError(f"{name} must be a positive integer") from error
    if value < 1:
        raise RuntimeError(f"{name} must be a positive integer")
    return value


def _nonnegative_float_setting(
    environ: Mapping[str, str],
    name: str,
    default: float,
) -> float:
    raw = environ.get(name, str(default))
    try:
        value = float(raw)
    except ValueError as error:
        raise RuntimeError(f"{name} must be a non-negative finite number") from error
    if not math.isfinite(value) or value < 0:
        raise RuntimeError(f"{name} must be a non-negative finite number")
    return value


def acquire_migration_lock(connection: Connection, config: MigrationRuntimeConfig) -> None:
    """Take the application's migration lock until ``connection``'s transaction ends.

    PostgreSQL only; elsewhere a no-op. For a one-shot command that must not
    run beside a migration or a starting application.
    """

    if connection.dialect.name != "postgresql":
        return
    timeout = config.advisory_lock_timeout_seconds
    connection.exec_driver_sql(f"SET LOCAL lock_timeout = '{timeout}s'")
    connection.execute(
        sa.text("SELECT pg_advisory_xact_lock(:lock_id)"),
        {"lock_id": migration_advisory_lock_id(config.app_namespace)},
    )
    # A statement after the advisory lock gets its own, shorter timeout
    # (inheriting the advisory one only when turned off): an ALTER TABLE
    # that waits for a table lock queues every later query on that table.
    statement_timeout = config.statement_lock_timeout_seconds
    if statement_timeout is not None:
        connection.exec_driver_sql(f"SET LOCAL lock_timeout = '{statement_timeout}s'")


class AlembicMigrationRuntime:
    """Execute an application's Alembic lifecycle with shared safety rules."""

    def __init__(
        self,
        config: MigrationRuntimeConfig,
        *,
        head_schema_validator: HeadSchemaValidator | None = None,
        preflight_validator: PreflightValidator | None = None,
        require_unicode_case_folding: bool = True,
        require_unicode_ctype: bool = False,
        allow_unstamped_database: bool = False,
        sqlite_foreign_keys: bool = True,
    ) -> None:
        """A non-empty database without an Alembic revision is always refused
        unless ``allow_unstamped_database`` is set: an application that adopts
        a legacy schema opts in, and its ``preflight_validator`` then decides.
        The validator adds checks; it never replaces this refusal.

        ``require_unicode_case_folding`` (True by default since 1.5.0):
        ``upgrade`` and ``preflight`` refuse a PostgreSQL database that folds
        ASCII letters only (``LC_CTYPE=C``), naming its locale, how to
        recreate it and how to opt out, before anything else happens to it.
        An application whose lookups and unique indexes do not rely on
        ``lower()`` beyond ASCII may pass False.

        ``sqlite_foreign_keys`` (SQLite only): foreign-key enforcement on the
        runtime's connections, on by default. An application whose revisions
        rebuild parent tables (Alembic batch ``recreate="always"``) passes
        False, as it passes ``run_alembic_env(sqlite_foreign_keys=False)``:
        the pragma is set when a connection opens, before the upgrade's
        ``BEGIN`` (SQLite ignores it inside a transaction), and the upgrade
        stays one transaction either way. With it off, ``upgrade`` runs
        ``PRAGMA foreign_key_check`` before it commits and refuses (rolls
        back) an upgrade that left new violations.

        ``require_unicode_ctype`` is for an application that relies on a
        feature classifying characters by the libc ``LC_CTYPE`` whatever the
        collation provider, such as ``pg_trgm``: ``upgrade`` and
        ``preflight`` then also refuse a ``C`` or ``POSIX`` ``LC_CTYPE``, at
        the same point, even where ``lower()`` folds Unicode (a builtin
        ``C.UTF-8`` database on a cluster initialised with ``C``).
        """
        self.config = config
        self.head_schema_validator = head_schema_validator
        self.preflight_validator = preflight_validator
        self.require_unicode_case_folding = require_unicode_case_folding
        self.require_unicode_ctype = require_unicode_ctype
        self.sqlite_foreign_keys = sqlite_foreign_keys
        if allow_unstamped_database and preflight_validator is None:
            raise ValueError(
                "allow_unstamped_database needs a preflight_validator that "
                "decides which unstamped schema to accept"
            )
        self.allow_unstamped_database = allow_unstamped_database

    @property
    def sync_database_url(self) -> URL:
        return resolve_sync_database_url(self.config.database_url)

    @property
    def advisory_lock_id(self) -> int:
        return migration_advisory_lock_id(self.config.app_namespace)

    def alembic_config(self) -> Config:
        """Create a fresh Alembic config for one operation."""

        return Config(str(Path(self.config.alembic_ini_path)))

    def head_revision(self) -> str:
        """Return the sole Alembic head, rejecting accidental branches."""

        heads = ScriptDirectory.from_config(self.alembic_config()).get_heads()
        if len(heads) != 1:
            raise RuntimeError(f"Expected exactly one Alembic head, found {heads!r}")
        return str(heads[0])

    def schema_at_head_readiness_check(self) -> ReadinessCheck:
        """A ``readiness_checks`` entry: ready only while the schema is at head.

        The entrypoint checks the head once, at start. A restore from backup,
        a manual downgrade or another release migrating under the running app
        changes the schema afterwards; this check then answers
        ``schema_not_at_head`` and ``/api/ready`` answers 503. It reads
        ``alembic_version`` with one SELECT per readiness request. The head
        is read from the migration scripts when the check is made, so a
        branched history fails at startup.
        """

        head = self.head_revision()

        async def schema_at_head(db: Any) -> NotReady | None:
            result = await db.execute(
                sa.text("SELECT version_num FROM alembic_version")
            )
            if [str(value) for value in result.scalars()] != [head]:
                return NotReady(
                    "schema_not_at_head: the database schema is not the one "
                    "this release migrates to"
                )
            return None

        return schema_at_head

    def _create_engine(self) -> sa.Engine:
        engine = sa.create_engine(
            self.sync_database_url, poolclass=sa.pool.NullPool, hide_parameters=True
        )
        dialect = getattr(getattr(engine, "dialect", None), "name", None)
        if dialect == "sqlite":
            _sqlite_migration_engine(engine, foreign_keys=self.sqlite_foreign_keys)
        elif dialect == "postgresql":
            hide_refused_rows(engine)
        return engine

    def wait_for_database(
        self,
        *,
        on_retry: RetryReporter | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Retry connectivity only.

        Migration and validation errors are intentionally outside this retry
        loop, so a broken migration fails the release exactly once.
        """

        attempts = self.config.connect_attempts
        interval = self.config.connect_interval_seconds
        engine = self._create_engine()
        try:
            for attempt in range(1, attempts + 1):
                try:
                    with engine.connect() as connection:
                        connection.execute(sa.text("SELECT 1"))
                    return
                except OperationalError:
                    if attempt == attempts:
                        raise
                    if on_retry is not None:
                        on_retry(attempt, attempts, interval)
                    sleep(interval)
        finally:
            engine.dispose()

    def upgrade(self) -> str:
        """Upgrade once to the sole head in one transaction."""

        expected_head = self.head_revision()
        alembic_config = self.alembic_config()
        engine = self._create_engine()
        try:
            with engine.begin() as connection:
                self._refuse_unsupported_locale(connection)
                self._acquire_migration_lock(connection)
                alembic_config.attributes["connection"] = connection
                unchecked = self._unchecked_sqlite_foreign_keys(connection)
                before = _sqlite_foreign_key_violations(connection) if unchecked else Counter()
                command.upgrade(alembic_config, "head")
                if unchecked:
                    _refuse_new_sqlite_foreign_key_violations(connection, before)
                self._assert_at_head(connection, expected_head)
                if self.head_schema_validator is not None:
                    self.head_schema_validator(connection, expected_head)
        finally:
            engine.dispose()
        return expected_head

    def _unchecked_sqlite_foreign_keys(self, connection: Connection) -> bool:
        """Whether this upgrade runs on SQLite with enforcement off."""

        return not self.sqlite_foreign_keys and connection.dialect.name == "sqlite"

    def preflight(self) -> MigrationPreflightContext:
        """Validate the deployed revision without modifying the database."""

        alembic_config = self.alembic_config()
        scripts = ScriptDirectory.from_config(alembic_config)
        heads = scripts.get_heads()
        if len(heads) != 1:
            raise RuntimeError(f"Expected exactly one Alembic head, found {heads!r}")
        head = str(heads[0])
        known_revisions = {
            str(revision.revision)
            for revision in scripts.walk_revisions(base="base", head=head)
        }

        engine = self._create_engine()
        try:
            with engine.connect() as connection:
                transaction = connection.begin()
                try:
                    self._refuse_unsupported_locale(connection)
                    self._make_transaction_read_only(connection)
                    table_names = frozenset(
                        str(name)
                        for name in sa.inspect(connection).get_table_names()
                        if not str(name).startswith("sqlite_")
                    )
                    current_revision = self._preflight_revision(
                        connection,
                        table_names=table_names,
                        known_revisions=known_revisions,
                    )
                    context = MigrationPreflightContext(
                        head_revision=head,
                        current_revision=current_revision,
                        table_names=table_names,
                    )
                    if context.is_unstamped and not (
                        self.allow_unstamped_database
                        and self.preflight_validator is not None
                    ):
                        raise RuntimeError(
                            "Non-empty database is missing the Alembic revision table"
                        )
                    if self.preflight_validator is not None:
                        self.preflight_validator(connection, context)
                    if context.is_at_head:
                        self._assert_at_head(connection, head)
                        if self.head_schema_validator is not None:
                            self.head_schema_validator(connection, head)
                    return context
                finally:
                    transaction.rollback()
        finally:
            engine.dispose()

    def _refuse_unsupported_locale(self, connection: Connection) -> None:
        # First, before the lock and any validator: a refused database is
        # left exactly as it was found.
        if self.require_unicode_case_folding:
            problem = unicode_case_folding_problem(connection)
            if problem is not None:
                raise RuntimeError(
                    case_folding_refusal(problem, "AlembicMigrationRuntime")
                )
        if self.require_unicode_ctype:
            problem = unicode_character_type_problem(connection)
            if problem is not None:
                raise RuntimeError(problem)

    def _preflight_revision(
        self,
        connection: Connection,
        *,
        table_names: frozenset[str],
        known_revisions: set[str],
    ) -> str | None:
        if not table_names or "alembic_version" not in table_names:
            return None
        revisions = [
            str(value)
            for value in connection.scalars(
                sa.text("SELECT version_num FROM alembic_version")
            )
        ]
        if len(revisions) != 1:
            raise RuntimeError(
                f"Expected exactly one Alembic revision, found {revisions!r}"
            )
        current = revisions[0]
        if current not in known_revisions:
            raise RuntimeError(f"Unknown deployed Alembic revision: {current}")
        return current

    def _assert_at_head(self, connection: Connection, expected_head: str) -> None:
        revisions = [
            str(value)
            for value in connection.scalars(
                sa.text("SELECT version_num FROM alembic_version")
            )
        ]
        if revisions != [expected_head]:
            raise RuntimeError(
                f"Expected Alembic head {expected_head}, found {revisions!r}"
            )

    def _acquire_migration_lock(self, connection: Connection) -> None:
        acquire_migration_lock(connection, self.config)

    @staticmethod
    def _make_transaction_read_only(connection: Connection) -> None:
        if connection.dialect.name == "postgresql":
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        elif connection.dialect.name == "sqlite":
            connection.exec_driver_sql("PRAGMA query_only=ON")


def run_migration_entrypoint(
    runtime: AlembicMigrationRuntime,
    *,
    start_application: ApplicationStarter,
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    log: LogWriter = print,
    description: str = "Run the API or one-shot database release operations.",
) -> MigrationOperation:
    """Run the standard self-hosted/managed-deploy entrypoint contract."""

    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument(
        "--migrate-only",
        action="store_true",
        help="apply Alembic migrations and exit without starting the API",
    )
    operation.add_argument(
        "--migration-preflight",
        action="store_true",
        help="validate the deployed revision without modifying it",
    )
    args = parser.parse_args(argv)

    def report_retry(attempt: int, attempts: int, interval: float) -> None:
        log(
            f"Database is not ready (attempt {attempt}/{attempts}); "
            f"retrying in {interval:g}s..."
        )

    if args.migrate_only:
        log("Waiting for the database...")
        runtime.wait_for_database(on_retry=report_retry)
        log("Running database migrations...")
        runtime.upgrade()
        return MigrationOperation.MIGRATE_ONLY

    if args.migration_preflight:
        log("Waiting for the database...")
        runtime.wait_for_database(on_retry=report_retry)
        log("Running read-only migration preflight...")
        result = runtime.preflight()
        log(result.summary())
        return MigrationOperation.PREFLIGHT

    if auto_migrate_enabled(environ):
        log("Waiting for the database...")
        runtime.wait_for_database(on_retry=report_retry)
        log("Running startup database migration...")
        runtime.upgrade()
    else:
        log(
            "Startup database migration disabled; expecting a managed one-shot migration"
        )

    start_application(str(args.host), int(args.port))
    return MigrationOperation.START_APPLICATION


_SqliteViolation = tuple[str, str, tuple[str, ...], tuple[Any, ...] | None]


def _sqlite_foreign_key_violations(connection: Connection) -> Counter[_SqliteViolation]:
    """Violations keyed on ``(child table, parent table, the foreign key's
    child columns, the child row's primary key)``. Not on the rowid ``foreign_key_check`` reports: a batch
    rebuild copies rows with ``INSERT ... SELECT``, which renumbers the
    implicit rowid of a table without an INTEGER PRIMARY KEY, so an orphan
    that was already there would come back under a new rowid. A row with no
    primary key to name it (a table without one, or a WITHOUT ROWID table,
    whose rows the check reports without a rowid) is counted per foreign key
    instead. The foreign key is named by its columns, not by the check's fkid,
    which a rebuild that adds one renumbers."""

    primary_keys: dict[str, list[str]] = {}
    foreign_keys: dict[str, dict[int, tuple[str, ...]]] = {}
    violations: Counter[_SqliteViolation] = Counter()
    for row in connection.exec_driver_sql("PRAGMA foreign_key_check").all():
        child, rowid, parent, fkid = str(row[0]), row[1], str(row[2]), int(row[3])
        if child not in primary_keys:
            columns = connection.exec_driver_sql(
                f"PRAGMA table_info({_sqlite_identifier(child)})"
            ).all()
            primary_keys[child] = [
                str(column[1]) for column in sorted(columns, key=lambda c: c[5]) if column[5]
            ]
            references: dict[int, list[tuple[int, str]]] = {}
            for reference in connection.exec_driver_sql(
                f"PRAGMA foreign_key_list({_sqlite_identifier(child)})"
            ).all():
                references.setdefault(int(reference[0]), []).append(
                    (int(reference[1]), str(reference[3]))
                )
            foreign_keys[child] = {
                key: tuple(name for _seq, name in sorted(names))
                for key, names in references.items()
            }
        identity: tuple[Any, ...] | None = None
        if primary_keys[child] and rowid is not None:
            selected = ", ".join(_sqlite_identifier(name) for name in primary_keys[child])
            found = connection.exec_driver_sql(
                f"SELECT {selected} FROM {_sqlite_identifier(child)} WHERE rowid = ?",
                (rowid,),
            ).first()
            identity = tuple(found) if found is not None else None
        violations[(child, parent, foreign_keys[child].get(fkid, ()), identity)] += 1
    return violations


def _sqlite_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _refuse_new_sqlite_foreign_key_violations(
    connection: Connection, before: Counter[_SqliteViolation]
) -> None:
    """The last step of SQLite's table-rebuild procedure: with enforcement off,
    check what it would have refused, inside the upgrade's transaction, so a
    revision that left orphans rolls the whole upgrade back. Violations that
    were there before the upgrade are not its doing and are left alone: a
    violating row is told by its primary key and foreign key, so removing one
    orphan does not pay for a new one."""

    new = _sqlite_foreign_key_violations(connection) - before
    if new:
        tables = sorted({violation[0] for violation in new})
        raise RuntimeError(
            f"The migrations left {new.total()} new foreign-key violation(s) in "
            f"{', '.join(tables)}; the upgrade was rolled back and the database "
            "is unchanged"
        )


def _sqlite_migration_engine(engine: sa.Engine, *, foreign_keys: bool) -> None:
    """Make a pysqlite engine run DDL inside the migration's transaction.

    pysqlite opens a transaction only before the first DML statement, so a
    revision's ``CREATE TABLE`` ran outside it: a revision that failed after
    its first ``INSERT`` rolled back the data and ``alembic_version`` but
    kept the tables, and every retry died on "table already exists". This is
    SQLAlchemy's documented recipe: the driver leaves transactions alone and
    SQLAlchemy emits ``BEGIN`` itself.
    """

    @sa.event.listens_for(engine, "connect")
    def _connect(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.isolation_level = None
        # Said either way: a SQLite built with enforcement on by default
        # (SQLITE_DEFAULT_FOREIGN_KEYS=1) would otherwise keep it.
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
        finally:
            cursor.close()

    @sa.event.listens_for(engine, "begin")
    def _begin(connection: Connection) -> None:
        connection.exec_driver_sql("BEGIN")


def run_alembic_env(
    target_metadata: sa.MetaData | Sequence[sa.MetaData] | None,
    *,
    database_url: str | URL | None = None,
    sqlite_foreign_keys: bool = True,
    configure_logging: bool = True,
    **configure_options: Any,
) -> None:
    """The whole body of an application's Alembic ``env.py``.

    ``env.py`` becomes the model imports plus one call::

        from inator_backend_kit import run_alembic_env

        from app.config import DATABASE_URL
        from db.base import Base
        import db.models  # noqa: F401  (registers every table)

        run_alembic_env(Base.metadata, database_url=DATABASE_URL)

    Online, it migrates on the connection ``AlembicMigrationRuntime`` hands
    over (``config.attributes["connection"]``), or opens one from
    ``database_url`` (an async URL is turned into its sync driver) or the ini
    file's ``sqlalchemy.url``. A SQLite connection it opens enforces foreign
    keys, as the application's engine does, so a migration's data step meets
    the same constraints in tests as on PostgreSQL, and runs every pending
    revision, DDL included, in one transaction: a failed revision leaves
    nothing behind, as on PostgreSQL. Offline (``--sql``), it
    renders literal SQL. ``configure_logging`` applies the ini file's logging
    sections, when it has them, without disabling loggers created earlier (pytest's ``caplog``
    keeps working). ``configure_options`` go to ``context.configure``, e.g.
    ``compare_type=True`` or ``render_as_batch=True``.
    """

    from logging.config import fileConfig

    from alembic import context

    config = context.config
    if (
        configure_logging
        and config.config_file_name is not None
        and config.file_config.has_section("loggers")
    ):
        fileConfig(config.config_file_name, disable_existing_loggers=False)
    if database_url is not None:
        config.set_main_option(
            "sqlalchemy.url",
            resolve_sync_database_url(database_url)
            .render_as_string(hide_password=False)
            .replace("%", "%%"),
        )

    if context.is_offline_mode():
        context.configure(
            url=config.get_main_option("sqlalchemy.url"),
            target_metadata=target_metadata,
            literal_binds=True,
            dialect_opts={"paramstyle": "named"},
            **configure_options,
        )
        with context.begin_transaction():
            context.run_migrations()
        return

    def migrate(connection: Connection) -> None:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            **configure_options,
        )
        with context.begin_transaction():
            context.run_migrations()

    supplied = config.attributes.get("connection")
    if supplied is not None:
        migrate(supplied)
        return

    engine = sa.engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=sa.pool.NullPool,
        hide_parameters=True,
    )
    if engine.dialect.name == "postgresql":
        hide_refused_rows(engine)
    if engine.dialect.name == "sqlite":
        _sqlite_migration_engine(engine, foreign_keys=sqlite_foreign_keys)
        # Alembic treats SQLite DDL as non-transactional and commits after
        # each revision; with DDL inside the transaction now, run them all
        # in one, as on PostgreSQL.
        configure_options.setdefault("transactional_ddl", True)

    try:
        with engine.connect() as connection:
            migrate(connection)
    finally:
        engine.dispose()
