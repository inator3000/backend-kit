"""Test helpers for applications: databases that behave like production, one
PostgreSQL switch, an in-process HTTP client.

Applications built SQLite engines by hand in their tests, and most of those
engines ran without foreign keys, so a test that orphaned rows passed and
production refused the same write. Each application also invented its own
environment variable for the opt-in PostgreSQL suite and its own ASGI client.

- :func:`sqlite_test_engine` / :func:`sqlite_test_sync_engine`: a file
  database with ``PRAGMA foreign_keys=ON`` on every connection, as the
  application's own engine has. A file, not ``:memory:``: SQLAlchemy 2.1
  invalidates a connection whose statement is cancelled, and an in-memory
  database would vanish with it.
- PostgreSQL: one variable, ``INATOR_TEST_POSTGRES_URL`` (a server URL,
  any driver; a URL without one, ``postgresql://``, means asyncpg, the
  driver the fleet's applications run on). Load the plugin with ``pytest_plugins =
  ["inator_backend_kit.testing"]`` in ``conftest.py``; the ``postgres_url``
  fixture skips without the variable, and ``postgres_database`` gives each
  test a scratch database it drops afterwards. With
  ``INATOR_TEST_POSTGRES_REQUIRED=1`` (set it in CI) a missing URL fails the
  test instead of skipping it. Scratch databases fold case beyond ASCII even
  on a server initialised with the ``C`` locale (:func:`create_test_database`).
- ``postgres_schema_database``: a scratch database per test that already
  has the application's schema and no rows. The schema is built once per
  session (per xdist worker) into a template by the builder the application
  names in the ``postgres_schema_builder`` fixture
  (:func:`metadata_schema_builder`, or a function that runs
  :func:`migrate_test_database`), and each test gets a copy of it
  (``CREATE DATABASE ... TEMPLATE``): what one test leaves behind, rows or
  schema changes, never reaches the next. ``postgres_database`` is a copy of
  an empty template the same way. Both drop their databases on a thread of
  their own (:class:`ScratchDatabases`): ``DROP DATABASE`` waits for a
  checkpoint, and the tests no longer wait for it.
- ``postgres_migrated_database``: the application's Alembic head, migrated
  once per session into a scratch database, and put back before every test
  to the state the migrations left: every table emptied, the rows the
  migrations inserted restored, every sequence reset. The application names
  its ``alembic.ini`` by overriding the ``postgres_alembic_config`` fixture.
  The reset is a ``TRUNCATE``, not a rolled-back transaction, so code under
  test may commit, open its own engines and sessions, and run concurrent
  connections (``SKIP LOCKED`` claims) as it does in production.
- :func:`asgi_client` and :func:`sign_in`: an ``httpx.AsyncClient`` on the
  app in process, with the ``Origin`` header the kit's browser sessions
  require, and the bearer header of a signed-in user.

Needs the ``testing`` extra (pytest, httpx, aiosqlite).
"""

from __future__ import annotations

import asyncio
import io
import os
import queue
import re
import secrets
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Connection, URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from .database import _nest_sqlite_savepoints
from .database_locale import (
    unicode_case_folding_problem,
    unicode_character_type_problem,
)
from .env import env_bool
from .migrations import resolve_sync_database_url

_T = TypeVar("_T")

POSTGRES_URL_ENV = "INATOR_TEST_POSTGRES_URL"
POSTGRES_REQUIRED_ENV = "INATOR_TEST_POSTGRES_REQUIRED"
DEFAULT_TEST_ORIGIN = "https://app.test"


def _configure_test_sqlite(engine: sa.Engine) -> None:
    # Foreign keys as PostgreSQL enforces them; no fsync per commit, since a
    # test database is thrown away (movie's suite: 30-45 s -> 14 s).
    @sa.event.listens_for(engine, "connect")
    def _test_pragmas(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA synchronous=OFF")
        finally:
            cursor.close()

    # A savepoint nests in its session's transaction, as with the app's engine.
    _nest_sqlite_savepoints(engine)


def sqlite_test_engine(path: str | Path, **engine_options: Any) -> AsyncEngine:
    """An aiosqlite engine on the file ``path``: foreign keys enforced, no fsync."""

    engine = create_async_engine(f"sqlite+aiosqlite:///{Path(path)}", **engine_options)
    _configure_test_sqlite(engine.sync_engine)
    return engine


def sqlite_test_sync_engine(path: str | Path, **engine_options: Any) -> sa.Engine:
    """A pysqlite engine on the file ``path``: foreign keys enforced, no fsync."""

    engine = sa.create_engine(f"sqlite:///{Path(path)}", **engine_options)
    _configure_test_sqlite(engine)
    return engine


POSTGRES_DEFAULT_TEST_DRIVER = "postgresql+asyncpg"


def postgres_test_url(environ: Mapping[str, str] | None = None) -> str | None:
    """``INATOR_TEST_POSTGRES_URL``, or None when it is unset or blank.

    A URL without a driver (``postgresql://``) gets asyncpg: SQLAlchemy's own
    default is psycopg 3, which no application installs, so every PostgreSQL
    test would fail on its import instead of running.
    """

    source = os.environ if environ is None else environ
    value = source.get(POSTGRES_URL_ENV, "").strip()
    if not value:
        return None
    try:
        url = make_url(value)
    except sa.exc.ArgumentError:
        return value
    if url.drivername != "postgresql":
        return value
    return url.set(drivername=POSTGRES_DEFAULT_TEST_DRIVER).render_as_string(
        hide_password=False
    )


def _postgres_url_or_skip() -> str:
    url = postgres_test_url()
    if url is not None:
        return url
    message = f"{POSTGRES_URL_ENV} is not set"
    if env_bool(POSTGRES_REQUIRED_ENV, False):
        pytest.fail(f"{message}, but {POSTGRES_REQUIRED_ENV} requires PostgreSQL")
    pytest.skip(message)


def _on_connection(
    url: URL, work: Callable[[Connection], _T], *, autocommit: bool = False
) -> _T:
    # ``work`` gets a synchronous Connection whatever the URL's driver is;
    # an async driver runs it through run_sync. Committed when it returns.
    options: dict[str, Any] = {"poolclass": sa.pool.NullPool}
    if autocommit:
        options["isolation_level"] = "AUTOCOMMIT"
    if url.get_dialect().is_async:

        async def run() -> _T:
            engine = create_async_engine(url, **options)
            try:
                async with engine.begin() as connection:
                    return await connection.run_sync(work)
            finally:
                await engine.dispose()

        return asyncio.run(run())
    sync_engine = sa.create_engine(url, **options)
    try:
        with sync_engine.begin() as connection:
            return work(connection)
    finally:
        sync_engine.dispose()


_DATABASE_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
UNICODE_TEST_LOCALE = "C.UTF-8"


def _unicode_problem(connection: Connection) -> str | None:
    return unicode_case_folding_problem(connection) or unicode_character_type_problem(
        connection
    )


def create_test_database(
    server_url: str | URL, name: str | None = None, *, template: str | None = None
) -> str:
    """Create an empty database on ``server_url``'s server; its URL.

    With ``template`` (the name of a database this function made earlier)
    the new database is a copy of that one instead, tables and rows
    included: ``CREATE DATABASE ... TEMPLATE`` copies the template's blocks
    (the default ``WAL_LOG`` strategy: no ``CREATE TABLE`` runs again, and
    no checkpoint is forced) and needs no connection to the template while
    it runs. The copy keeps the template's encoding and locale, so it is not
    checked again.

    The database is created as a plain ``CREATE DATABASE`` would make it
    (the server's ``template1``, encoding and locale) when that database
    folds case beyond ASCII and classifies non-ASCII letters, which is what
    production runs on (``postgres`` images with ``LANG=en_US.utf8``). On a
    server initialised with the ``C`` locale it does neither: ``lower('Ä')``
    stays ``'Ä'`` and a test of a ``lower()`` unique index passes or fails
    for the wrong reason. Such a database is recreated from ``template0``
    with the ``C.UTF-8`` locale (the builtin provider on PostgreSQL 17+). A
    database that still does not fold Unicode is dropped and refused with the
    reason. ``name`` defaults to ``inator_test_<random>``.
    """

    server = make_url(server_url)
    name = name or f"inator_test_{secrets.token_hex(6)}"
    if not _DATABASE_NAME.fullmatch(name):
        raise ValueError(f"not a plain lowercase database name: {name!r}")
    database = server.set(database=name)

    def create(statement: str) -> str | None:
        _on_connection(
            server,
            lambda connection: connection.execute(sa.text(statement)),
            autocommit=True,
        )
        try:
            return _on_connection(database, _unicode_problem)
        except BaseException:
            drop_test_database(database, server)
            raise

    if template is not None:
        if not _DATABASE_NAME.fullmatch(template):
            raise ValueError(f"not a plain lowercase database name: {template!r}")
        _on_connection(
            server,
            lambda connection: connection.execute(
                sa.text(f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
            ),
            autocommit=True,
        )
        return database.render_as_string(hide_password=False)

    problem = create(f'CREATE DATABASE "{name}"')
    if problem is None:
        return database.render_as_string(hide_password=False)
    drop_test_database(database, server)
    version = _on_connection(
        server,
        lambda connection: int(
            connection.scalar(sa.text("SELECT current_setting('server_version_num')"))
        ),
    )
    provider = "LOCALE_PROVIDER builtin " if version >= 170000 else ""
    problem = create(
        f'CREATE DATABASE "{name}" TEMPLATE template0 ENCODING \'UTF8\' '
        f"{provider}LOCALE '{UNICODE_TEST_LOCALE}'"
    )
    if problem is not None:
        drop_test_database(database, server)
        raise RuntimeError(f"test database cannot fold Unicode: {problem}")
    return database.render_as_string(hide_password=False)


def drop_test_database(
    database_url: str | URL, server_url: str | URL | None = None
) -> None:
    """Drop the database ``database_url`` names, closing its connections.

    The statement runs on ``server_url`` (the URL the database was created
    from), by default on the server's ``postgres`` database.
    """

    database = make_url(database_url)
    name = database.database or ""
    if not _DATABASE_NAME.fullmatch(name):
        raise ValueError(f"not a plain lowercase database name: {name!r}")
    server = (
        database.set(database="postgres") if server_url is None else make_url(server_url)
    )
    _on_connection(
        server,
        lambda connection: connection.execute(
            sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        ),
        autocommit=True,
    )


@pytest.fixture
def postgres_url() -> str:
    """The PostgreSQL server URL; skips (or fails, when required) without it."""

    return _postgres_url_or_skip()


SchemaBuilder = Callable[[str], None]
"""Builds an application's schema into the empty database whose URL it gets."""

_EMPTY = object()


class ScratchDatabases:
    """The scratch databases of one test session (one xdist worker).

    Every database it hands out is a copy of a template it built once:
    ``CREATE DATABASE ... TEMPLATE`` copies the template's blocks, where
    building a schema runs every ``CREATE TABLE`` again. The empty template is a plain
    :func:`create_test_database`; a schema template is that, then the
    builder. A template takes no connections (``ALLOW_CONNECTIONS false``),
    so nothing can change it or keep it from being copied.

    A database given back with :meth:`discard` is dropped by a thread of
    its own: ``DROP DATABASE`` waits for a checkpoint, and a test should not.
    At most ``backlog`` databases wait for it, so a run never piles them up
    on a small server; :meth:`close` drops the rest and then the templates.
    """

    def __init__(self, server_url: str | URL, *, backlog: int = 8) -> None:
        self.server_url = (
            server_url
            if isinstance(server_url, str)
            else server_url.render_as_string(hide_password=False)
        )
        self._templates: dict[object, str] = {}
        self._queue: queue.Queue[str | None] = queue.Queue(maxsize=max(1, backlog))
        self._failures: list[BaseException] = []
        self._dropper: threading.Thread | None = None

    def template(self, build: SchemaBuilder | None = None, *, key: object = None) -> str:
        """The name of the template ``build`` makes (the empty one without it).

        Built on first use and kept for the session, one per ``key``
        (default: the builder itself).
        """

        key = _EMPTY if build is None else (build if key is None else key)
        name = self._templates.get(key)
        if name is not None:
            return name
        url = create_test_database(
            self.server_url, f"inator_test_template_{secrets.token_hex(6)}"
        )
        name = make_url(url).database or ""
        try:
            if build is not None:
                build(url)
            server = make_url(self.server_url)
            _on_connection(
                server,
                lambda connection: connection.execute(
                    sa.text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :name AND pid <> pg_backend_pid()"
                    ),
                    {"name": name},
                ),
                autocommit=True,
            )
            _on_connection(
                server,
                lambda connection: connection.execute(
                    sa.text(f'ALTER DATABASE "{name}" WITH ALLOW_CONNECTIONS false')
                ),
                autocommit=True,
            )
        except BaseException:
            drop_test_database(url, self.server_url)
            raise
        self._templates[key] = name
        return name

    def create(self, build: SchemaBuilder | None = None, *, key: object = None) -> str:
        """A new database for one test: empty, or with ``build``'s schema; its URL."""

        return create_test_database(
            self.server_url, template=self.template(build, key=key)
        )

    def discard(self, database_url: str) -> None:
        """Drop the database soon, on the dropping thread."""

        if self._dropper is None:
            self._dropper = threading.Thread(
                target=self._drop_queued, name="inator-test-database-drops", daemon=True
            )
            self._dropper.start()
        self._queue.put(database_url)

    def _drop_queued(self) -> None:
        while (database_url := self._queue.get()) is not None:
            try:
                drop_test_database(database_url, self.server_url)
            except BaseException as failure:  # reported by close()
                self._failures.append(failure)

    def close(self) -> None:
        """Drop every database still waiting, then the templates."""

        if self._dropper is not None:
            self._queue.put(None)
            self._dropper.join()
            self._dropper = None
        server = make_url(self.server_url)
        while self._templates:
            _key, name = self._templates.popitem()
            try:
                drop_test_database(server.set(database=name), self.server_url)
            except BaseException as failure:
                self._failures.append(failure)
        failures, self._failures = self._failures, []
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup(
                f"{len(failures)} scratch databases could not be dropped", failures
            )


@pytest.fixture(scope="session")
def postgres_test_databases() -> Iterator[ScratchDatabases]:
    """This session's :class:`ScratchDatabases` on ``INATOR_TEST_POSTGRES_URL``."""

    databases = ScratchDatabases(_postgres_url_or_skip())
    try:
        yield databases
    finally:
        databases.close()


@pytest.fixture
def postgres_database(
    postgres_url: str, postgres_test_databases: ScratchDatabases
) -> Iterator[str]:
    """A fresh, empty database on that server for one test, dropped after it."""

    database = postgres_test_databases.create()
    try:
        yield database
    finally:
        postgres_test_databases.discard(database)


@pytest.fixture(scope="session")
def postgres_schema_builder() -> SchemaBuilder:
    """Builds the application's schema into an empty database (its URL).

    Override it in ``conftest.py`` to use ``postgres_schema_database``, for
    example with :func:`metadata_schema_builder` or a function that runs
    :func:`migrate_test_database`.
    """

    pytest.fail(
        "postgres_schema_database needs the application's schema: override "
        "the session fixture postgres_schema_builder in conftest.py, e.g. "
        "return metadata_schema_builder(Base.metadata)",
        pytrace=False,
    )


@pytest.fixture
def postgres_schema_database(
    postgres_url: str,
    postgres_test_databases: ScratchDatabases,
    postgres_schema_builder: SchemaBuilder,
) -> Iterator[str]:
    """A database of its own for one test with the application's schema and
    nothing in it, dropped after it: a copy of a template
    ``postgres_schema_builder`` filled once per session."""

    database = postgres_test_databases.create(postgres_schema_builder)
    try:
        yield database
    finally:
        postgres_test_databases.discard(database)


def metadata_schema_builder(metadata: sa.MetaData) -> SchemaBuilder:
    """A schema builder that runs ``metadata.create_all``.

    It connects through the synchronous driver (``psycopg2``), as
    :func:`migrate_test_database` does, so it also works from a fixture of
    a test that runs an event loop.
    """

    def build(database_url: str) -> None:
        _on_connection(resolve_sync_database_url(database_url), metadata.create_all)

    return build


_SYSTEM_SCHEMAS = (
    "n.nspname NOT IN ('pg_catalog', 'information_schema') "
    "AND n.nspname NOT LIKE 'pg\\_%' "
    # Objects an extension owns (its configuration tables, sequences) belong
    # to the extension, not to the application's data.
    "AND NOT EXISTS (SELECT 1 FROM pg_depend AS d "
    "WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')"
)


def _quoted(schema: str, name: str) -> str:
    return '"{}"."{}"'.format(schema.replace('"', '""'), name.replace('"', '""'))


@dataclass(slots=True)
class _Baseline:
    # Every application table, the rows the migrations left in some of them
    # (COPY text, parents before children) and every sequence's position.
    tables: list[str] = field(default_factory=list)
    rows: list[tuple[str, str, bytes]] = field(default_factory=list)
    sequences: list[tuple[str, int, bool]] = field(default_factory=list)
    # Tables with triggers of the application's own (not FK constraints),
    # and each such trigger's state as the migrations left it.
    triggered: list[str] = field(default_factory=list)
    trigger_states: list[tuple[str, str, str]] = field(default_factory=list)
    # Seeded rows reference each other across tables: no order of COPYs
    # satisfies the foreign keys one statement at a time.
    cyclic: bool = False

    @classmethod
    def capture(cls, connection: Connection) -> _Baseline:
        baseline = cls()
        listed = connection.execute(
            sa.text(
                "SELECT c.oid, n.nspname, c.relname, c.relkind FROM pg_class AS c "
                "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
                f"WHERE c.relkind IN ('r', 'p', 'S') AND {_SYSTEM_SCHEMAS} "
                "ORDER BY n.nspname, c.relname"
            )
        ).all()
        leaves: dict[int, str] = {}
        triggers: dict[int, list[tuple[str, str]]] = {}
        for relid, name, state in connection.execute(
            sa.text(
                "SELECT tgrelid, tgname, tgenabled::text FROM pg_trigger "
                "WHERE NOT tgisinternal ORDER BY tgrelid, tgname"
            )
        ):
            triggers.setdefault(relid, []).append((name, state))
        with_triggers = set(triggers)
        for oid, schema, name, kind in listed:
            qualified = _quoted(schema, name)
            if kind == "S":
                last_value, is_called = connection.execute(
                    sa.text(f"SELECT last_value, is_called FROM {qualified}")
                ).one()
                baseline.sequences.append((qualified, last_value, is_called))
                continue
            baseline.tables.append(qualified)
            if oid in with_triggers:
                baseline.triggered.append(qualified)
                baseline.trigger_states.extend(
                    (qualified, '"{}"'.format(name.replace('"', '""')), state)
                    for name, state in triggers[oid]
                )
            if kind == "r" and connection.scalar(
                sa.text(f"SELECT EXISTS (SELECT 1 FROM {qualified})")
            ):
                leaves[oid] = qualified
        cursor = connection.connection.dbapi_connection.cursor()  # type: ignore[union-attr]
        try:
            ordered, baseline.cyclic = _parents_first(connection, leaves)
            for oid in ordered:
                columns = ", ".join(
                    '"{}"'.format(column.replace('"', '""'))
                    for column in connection.scalars(
                        sa.text(
                            "SELECT attname FROM pg_attribute WHERE attrelid = :oid "
                            "AND attnum > 0 AND NOT attisdropped AND attgenerated = '' "
                            "ORDER BY attnum"
                        ),
                        {"oid": oid},
                    )
                )
                buffer = io.BytesIO()
                cursor.copy_expert(
                    f"COPY {leaves[oid]} ({columns}) TO STDOUT", buffer
                )
                baseline.rows.append((leaves[oid], columns, buffer.getvalue()))
        finally:
            cursor.close()
        return baseline

    def restore(self, connection: Connection) -> None:
        connection.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
        # The reset is not the application writing: an append-only table's
        # BEFORE TRUNCATE guard or an INSERT trigger on seeded rows must not
        # run (foreign keys, internal triggers, stay checked).
        try:
            for table in self.triggered:
                connection.execute(sa.text(f"ALTER TABLE {table} DISABLE TRIGGER USER"))
            if self.tables:
                connection.execute(sa.text(f"TRUNCATE TABLE {', '.join(self.tables)}"))
        except sa.exc.OperationalError as error:
            if getattr(error.orig, "pgcode", None) != "55P03":
                raise
            raise RuntimeError(
                "could not empty the test database within 10 s: a connection "
                "of an earlier test is still in a transaction (dispose the "
                "engines a test creates)"
            ) from error
        if self.cyclic:
            # The rows were consistent when captured; checking each COPY
            # against tables not filled yet can only refuse them. Needs a
            # superuser, as a test server's role is.
            connection.execute(sa.text("SET LOCAL session_replication_role = replica"))
        cursor = connection.connection.dbapi_connection.cursor()  # type: ignore[union-attr]
        try:
            for table, columns, data in self.rows:
                cursor.copy_expert(f"COPY {table} ({columns}) FROM STDIN", io.BytesIO(data))
        finally:
            cursor.close()
        if self.cyclic:
            connection.execute(sa.text("SET LOCAL session_replication_role = origin"))
        # Each trigger as the migrations left it: one they disabled stays off.
        for table, trigger, state in self.trigger_states:
            enable = _TRIGGER_ENABLE.get(state)
            if enable is not None:
                connection.execute(sa.text(f"ALTER TABLE {table} {enable} {trigger}"))
        for sequence, last_value, is_called in self.sequences:
            connection.execute(
                sa.text("SELECT setval(CAST(:sequence AS regclass), :value, :called)"),
                {"sequence": sequence, "value": last_value, "called": is_called},
            )


_TRIGGER_ENABLE = {
    "O": "ENABLE TRIGGER",
    "R": "ENABLE REPLICA TRIGGER",
    "A": "ENABLE ALWAYS TRIGGER",
}


def _parents_first(
    connection: Connection, tables: Mapping[int, str]
) -> tuple[list[int], bool]:
    # Seeded tables ordered so that a referenced table is filled before the
    # tables that reference it; a cycle keeps catalog order for its members
    # and is reported, since no order then satisfies the foreign keys.
    edges = connection.execute(
        sa.text(
            "SELECT conrelid, confrelid FROM pg_constraint "
            "WHERE contype = 'f' AND conrelid <> confrelid"
        )
    ).all()
    parents = {oid: set() for oid in tables}
    for child, parent in edges:
        if child in tables and parent in tables:
            parents[child].add(parent)
    ordered: list[int] = []
    cyclic = False
    while parents:
        ready = [oid for oid, needs in parents.items() if not needs]
        if not ready:
            cyclic = True
            ready = [next(iter(parents))]
        for oid in ready:
            ordered.append(oid)
            del parents[oid]
        for needs in parents.values():
            needs.difference_update(ready)
    return ordered, cyclic


@dataclass(slots=True)
class MigratedTestDatabase:
    """A scratch database at the application's Alembic head.

    ``url`` keeps the driver of ``INATOR_TEST_POSTGRES_URL``; ``reset()``
    puts the data back to the state the migrations left.
    """

    url: str
    _baseline: _Baseline

    def reset(self) -> None:
        _on_connection(
            resolve_sync_database_url(self.url), self._baseline.restore
        )


def migrate_test_database(database_url: str | URL, alembic_config: Any) -> None:
    """Upgrade the database to the Alembic head of ``alembic_config``.

    ``alembic_config`` is the path of ``alembic.ini`` or an
    ``alembic.config.Config``. The migrations run on a connection handed
    over in ``config.attributes["connection"]``, as
    ``AlembicMigrationRuntime`` hands it to ``run_alembic_env``, through the
    synchronous driver (``psycopg2``) the runtime uses.
    """

    from alembic import command
    from alembic.config import Config

    config = (
        alembic_config
        if isinstance(alembic_config, Config)
        else Config(str(Path(alembic_config)))
    )

    def upgrade(connection: Connection) -> None:
        config.attributes["connection"] = connection
        try:
            command.upgrade(config, "head")
        finally:
            config.attributes.pop("connection", None)

    _on_connection(resolve_sync_database_url(database_url), upgrade)


@pytest.fixture(scope="session")
def postgres_alembic_config() -> Any:
    """The application's ``alembic.ini`` path or ``alembic.config.Config``.

    Override it in ``conftest.py`` to use ``postgres_migrated_database``.
    """

    pytest.fail(
        "postgres_migrated_database needs the application's Alembic "
        "configuration: override the session fixture postgres_alembic_config "
        "in conftest.py to return the path of alembic.ini",
        pytrace=False,
    )


@pytest.fixture(scope="session")
def postgres_migrated_session_database(
    postgres_alembic_config: Any,
) -> Iterator[MigratedTestDatabase]:
    """One scratch database per session, migrated to the Alembic head."""

    server = _postgres_url_or_skip()
    database = create_test_database(server)
    try:
        migrate_test_database(database, postgres_alembic_config)
        baseline = _on_connection(resolve_sync_database_url(database), _Baseline.capture)
        yield MigratedTestDatabase(database, baseline)
    finally:
        drop_test_database(database, server)


@pytest.fixture
def postgres_migrated_database(
    postgres_migrated_session_database: MigratedTestDatabase,
) -> str:
    """The migrated database's URL, data reset to what the migrations left."""

    postgres_migrated_session_database.reset()
    return postgres_migrated_session_database.url


def asgi_client(
    app: Any,
    *,
    origin: str | None = DEFAULT_TEST_ORIGIN,
    headers: Mapping[str, str] | None = None,
    client: tuple[str, int] = ("127.0.0.1", 50000),
    raise_app_exceptions: bool = True,
) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` that calls ``app`` in process at ``origin``.

    The base URL is ``origin`` and every request carries it as ``Origin``,
    so the kit's browser-session checks accept it when the app's public
    origin matches. ``client`` is the peer address rate limiters see.
    """

    base_url = origin or DEFAULT_TEST_ORIGIN
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=app, client=client, raise_app_exceptions=raise_app_exceptions
        ),
        base_url=base_url,
        headers={**({"Origin": origin} if origin else {}), **dict(headers or {})},
    )


async def sign_in(
    client: httpx.AsyncClient,
    username: str,
    password: str,
    *,
    path: str = "/api/auth/login",
) -> dict[str, str]:
    """Sign in through the kit's login route; the ``Authorization`` header to send.

    With browser sessions the refresh cookie stays in ``client``'s jar.
    """

    answer = await client.post(path, json={"username": username, "password": password})
    if answer.status_code != 200:
        raise AssertionError(f"sign-in failed: {answer.status_code} {answer.text}")
    return {"Authorization": f"Bearer {answer.json()['access_token']}"}


__all__ = [
    "DEFAULT_TEST_ORIGIN",
    "MigratedTestDatabase",
    "POSTGRES_REQUIRED_ENV",
    "POSTGRES_URL_ENV",
    "SchemaBuilder",
    "ScratchDatabases",
    "UNICODE_TEST_LOCALE",
    "asgi_client",
    "create_test_database",
    "drop_test_database",
    "metadata_schema_builder",
    "migrate_test_database",
    "postgres_alembic_config",
    "postgres_database",
    "postgres_migrated_database",
    "postgres_migrated_session_database",
    "postgres_schema_builder",
    "postgres_schema_database",
    "postgres_test_databases",
    "postgres_test_url",
    "postgres_url",
    "sign_in",
    "sqlite_test_engine",
    "sqlite_test_sync_engine",
]
