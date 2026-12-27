"""Shared async SQLAlchemy engine and session construction."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import math
import ssl
from typing import Any, Generic, TypeVar
from urllib.parse import urlencode

from sqlalchemy import event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ._refused_rows import hide_refused_rows
from .env import env_int, env_seconds
from .database_observability import (
    PoolPressureConfig,
    install_pool_pressure_logging,
)


SessionT = TypeVar("SessionT", bound=AsyncSession)

# The largest statement_timeout or idle_in_transaction_session_timeout
# PostgreSQL accepts, in milliseconds.
_POSTGRESQL_MAX_TIMEOUT_MS = 2_147_483_647


@dataclass(frozen=True, slots=True)
class EngineConfig:
    """Conservative defaults for Inator application database pools.

    ``statement_timeout_seconds`` and
    ``idle_in_transaction_session_timeout_seconds`` bound, on PostgreSQL, how
    long one pooled connection may run a query or sit idle inside an open
    transaction. ``None`` (the default) leaves the server's own setting; other
    databases ignore both.

    ``hide_parameters`` keeps the values of a failed statement out of the log:
    its parameters, and the row PostgreSQL repeats in the ``DETAIL`` of an
    error. The constraint, the column and the SQLSTATE stay readable.
    """

    pool_size: int = 20
    max_overflow: int = 10
    pool_timeout_seconds: float = 30.0
    pool_recycle_seconds: int | None = 1800
    pool_pre_ping: bool = True
    echo: bool = False
    hide_parameters: bool = True
    sqlite_foreign_keys: bool = True
    pool_pressure: PoolPressureConfig | None = None
    statement_timeout_seconds: float | None = None
    idle_in_transaction_session_timeout_seconds: float | None = None

    def __post_init__(self) -> None:
        if self.pool_size < 1:
            raise ValueError("pool_size must be at least 1")
        if self.max_overflow < 0:
            raise ValueError("max_overflow must be non-negative")
        if self.pool_timeout_seconds <= 0:
            raise ValueError("pool_timeout_seconds must be positive")
        if self.pool_recycle_seconds is not None and self.pool_recycle_seconds < 0:
            raise ValueError("pool_recycle_seconds must be non-negative or None")
        for name in (
            "statement_timeout_seconds",
            "idle_in_transaction_session_timeout_seconds",
        ):
            value = getattr(self, name)
            if value is None:
                continue
            # PostgreSQL reads 0 as "no timeout"; None already says that.
            if (
                isinstance(value, bool)
                or not isinstance(value, int | float)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"{name} must be a positive number of seconds or None")
            if _milliseconds(value) > _POSTGRESQL_MAX_TIMEOUT_MS:
                # PostgreSQL would refuse the SET on every new connection.
                raise ValueError(
                    f"{name} must be at most {_POSTGRESQL_MAX_TIMEOUT_MS // 1000} seconds"
                )


DEFAULT_STATEMENT_TIMEOUT_SECONDS = 60.0
DEFAULT_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS = 300.0


_ENVIRONMENT_SETTINGS = {
    "pool_size": "DB_POOL_SIZE",
    "max_overflow": "DB_MAX_OVERFLOW",
    "statement_timeout_seconds": "DB_STATEMENT_TIMEOUT_SECONDS",
    "idle_in_transaction_session_timeout_seconds": (
        "DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS"
    ),
}


def engine_config_from_env(
    environ: Mapping[str, str] | None = None,
    *,
    defaults: Mapping[str, Any] | None = None,
    **overrides: Any,
) -> EngineConfig:
    """The ``EngineConfig`` an application reads from its environment.

    ``DB_POOL_SIZE`` (default 20), ``DB_MAX_OVERFLOW`` (10),
    ``DB_STATEMENT_TIMEOUT_SECONDS`` (60) and
    ``DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS`` (300). A timeout of ``0``
    leaves the server's own setting, as PostgreSQL reads 0. Unlike
    ``EngineConfig()``, whose timeouts default to the server's, this bounds
    both: one runaway query or forgotten transaction cannot hold a pooled
    connection forever.

    ``defaults`` replaces the kit's default of any of these four settings,
    keyed by its ``EngineConfig`` field (``{"pool_size": 5}``); the
    environment still overrides it, and ``None`` for a timeout leaves the
    server's setting. ``overrides`` are passed to ``EngineConfig`` last and
    win over the environment.
    """

    chosen = dict(defaults or {})
    unknown = sorted(set(chosen) - set(_ENVIRONMENT_SETTINGS))
    if unknown:
        raise TypeError(
            "engine_config_from_env defaults only replace the settings read from "
            f"the environment ({', '.join(_ENVIRONMENT_SETTINGS)}); pass "
            f"{', '.join(unknown)} as a keyword argument instead"
        )

    def default(field: str, kit_default: float) -> Any:
        value = chosen.get(field, kit_default)
        # A default that is not a valid setting is the application's bug:
        # refuse it at import, not when the variable happens to be unset.
        EngineConfig(**{field: value})
        return value

    def timeout(field: str, kit_default: float) -> float | None:
        fallback = default(field, kit_default)
        value = env_seconds(
            _ENVIRONMENT_SETTINGS[field],
            0 if fallback is None else fallback,
            maximum=_POSTGRESQL_MAX_TIMEOUT_MS // 1000,
            environ=environ,
        )
        return None if value == 0 else value

    settings: dict[str, Any] = {
        "pool_size": env_int(
            "DB_POOL_SIZE", default("pool_size", 20), minimum=1, environ=environ
        ),
        "max_overflow": env_int(
            "DB_MAX_OVERFLOW", default("max_overflow", 10), minimum=0, environ=environ
        ),
        "statement_timeout_seconds": timeout(
            "statement_timeout_seconds", DEFAULT_STATEMENT_TIMEOUT_SECONDS
        ),
        "idle_in_transaction_session_timeout_seconds": timeout(
            "idle_in_transaction_session_timeout_seconds",
            DEFAULT_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS,
        ),
    }
    settings.update(overrides)
    return EngineConfig(**settings)


def _postgresql_session_settings(config: EngineConfig) -> dict[str, int]:
    """The ``SET`` values, in milliseconds, for each configured timeout."""

    settings: dict[str, int] = {}
    if config.statement_timeout_seconds is not None:
        settings["statement_timeout"] = _milliseconds(config.statement_timeout_seconds)
    if config.idle_in_transaction_session_timeout_seconds is not None:
        settings["idle_in_transaction_session_timeout"] = _milliseconds(
            config.idle_in_transaction_session_timeout_seconds
        )
    return settings


def _milliseconds(seconds: float) -> int:
    return max(1, math.ceil(seconds * 1000))


@dataclass(frozen=True, slots=True)
class AsyncSessionBundle:
    """An async engine and its consistently configured session factory."""

    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]

    async def dispose(self) -> None:
        """Release all pooled connections owned by the engine."""

        await self.engine.dispose()


class AsyncDatabaseRegistry(Generic[SessionT]):
    """Own lazy async database bundles keyed by their exact SQLAlchemy URL.

    Applications keep their small ``get_engine``/``get_session`` facades while
    sharing deterministic cache and shutdown behavior. The optional callback
    supports bounded app-specific instrumentation without leaking it into the
    registry lifecycle.
    """

    def __init__(
        self,
        *,
        config: EngineConfig | None = None,
        session_class: type[SessionT] = AsyncSession,
        expire_on_commit: bool = False,
        on_create: Callable[[AsyncSessionBundle], None] | None = None,
    ) -> None:
        self._config = config
        self._session_class = session_class
        self._expire_on_commit = expire_on_commit
        self._on_create = on_create
        self._databases: dict[str, AsyncSessionBundle] = {}

    def get(self, database_url: str | URL) -> AsyncSessionBundle:
        key = make_url(database_url).render_as_string(hide_password=False)
        database = self._databases.get(key)
        if database is None:
            database = create_async_session_bundle(
                database_url,
                config=self._config,
                session_class=self._session_class,
                expire_on_commit=self._expire_on_commit,
            )
            if self._on_create is not None:
                self._on_create(database)
            self._databases[key] = database
        return database

    def get_engine(self, database_url: str | URL) -> AsyncEngine:
        return self.get(database_url).engine

    def get_session_factory(
        self,
        database_url: str | URL,
    ) -> async_sessionmaker[SessionT]:
        return self.get(database_url).session_factory  # type: ignore[return-value]

    async def dispose(self) -> None:
        databases = tuple(self._databases.values())
        self._databases.clear()
        for database in databases:
            await database.dispose()


def _enable_sqlite_foreign_keys(
    dbapi_connection: object,
    _connection_record: object,
) -> None:
    cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


_SAVEPOINT_TRANSACTION = "inator_backend_kit.sqlite_savepoint_transaction"


def _nest_sqlite_savepoints(engine: Any) -> None:
    """Keeps a savepoint inside its session's transaction on a SQLite engine.

    pysqlite only begins a transaction before an INSERT, UPDATE or DELETE, so
    a session that had only read sends SAVEPOINT with no transaction around
    it. SQLite then starts one for the savepoint alone, and releasing the
    savepoint commits it: its writes were public at once and outlived the
    session's rollback. Here ``BEGIN`` comes first, so the savepoint is
    nested in a transaction that commits or rolls back with the session, as
    on PostgreSQL. SAVEPOINT already began a deferred transaction, so the
    locks taken are the same. How long they are held:

    - a savepoint that wrote keeps its locks until the session commits or
      rolls back (its writes are the session's, as on PostgreSQL);
    - one that only read ends that transaction as it is released or rolled
      back, as SQLite did before: a search in a savepoint holds no SHARED
      lock against another session's commit afterwards;
    - reads outside any savepoint stay in pysqlite's autocommit (beginning
      every transaction would hold read locks across awaits, and two
      sessions in one request would wait out the busy timeout);
    - a connection in AUTOCOMMIT is left alone: nothing would commit the
      ``BEGIN``, so a savepoint commits on release there, as asked.

    ``engine`` is the sync engine (``AsyncEngine.sync_engine``).
    """

    def opened(connection: Any, _name: object) -> None:
        info = connection.connection.info
        state = info.get(_SAVEPOINT_TRANSACTION)
        if state is not None:
            state["depth"] += 1
            return
        driver = connection.connection.driver_connection
        if driver.in_transaction or driver.isolation_level is None:
            return
        connection.exec_driver_sql("BEGIN")
        info[_SAVEPOINT_TRANSACTION] = {
            "depth": 1,
            "changes": driver.total_changes,
            "end": False,
        }

    def closing(connection: Any, _name: object, _context: object = None) -> None:
        info = connection.connection.info
        state = info.get(_SAVEPOINT_TRANSACTION)
        if state is None:
            return
        state["depth"] -= 1
        if state["depth"] > 0:
            return
        if connection.connection.driver_connection.total_changes == state["changes"]:
            state["end"] = True  # once the RELEASE / ROLLBACK TO has run
        else:
            del info[_SAVEPOINT_TRANSACTION]

    def closed(
        connection: Any,
        _cursor: object,
        statement: str,
        *_rest: object,
    ) -> None:
        if not statement.startswith(("RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")):
            return
        info = connection.connection.info
        state = info.get(_SAVEPOINT_TRANSACTION)
        if state is not None and state["end"]:
            del info[_SAVEPOINT_TRANSACTION]
            # Only read since BEGIN: ending it changes nothing but the locks.
            connection.connection.dbapi_connection.commit()

    def ended(connection: Any) -> None:
        connection.connection.info.pop(_SAVEPOINT_TRANSACTION, None)

    event.listen(engine, "savepoint", opened)
    event.listen(engine, "release_savepoint", closing)
    event.listen(engine, "rollback_savepoint", closing)
    event.listen(engine, "after_cursor_execute", closed)
    event.listen(engine, "commit", ended)
    event.listen(engine, "rollback", ended)


def _session_settings_listener(
    settings: dict[str, int],
) -> Callable[[object, object], None]:
    statements = tuple(f"SET {name} = {value}" for name, value in settings.items())

    def apply_session_settings(
        dbapi_connection: object,
        _connection_record: object,
    ) -> None:
        # Outside autocommit the driver would run the SETs inside the
        # connection's first transaction, and a rollback of that transaction
        # (a read-only request, a failed one) would silently undo them for
        # the life of the pooled connection.
        connection = dbapi_connection
        autocommit = connection.autocommit  # type: ignore[attr-defined]
        connection.autocommit = True  # type: ignore[attr-defined]
        try:
            cursor = connection.cursor()  # type: ignore[attr-defined]
            try:
                for statement in statements:
                    cursor.execute(statement)
            finally:
                cursor.close()
        finally:
            connection.autocommit = autocommit  # type: ignore[attr-defined]

    return apply_session_settings


LIBPQ_SSL_MODES = frozenset(
    {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}
)
# libpq's TLS options that asyncpg reads only from a connection string.
_DSN_ONLY_TLS_OPTIONS = (
    "sslrootcert",
    "sslcert",
    "sslkey",
    "sslpassword",
    "sslcrl",
    "sslnegotiation",
    "ssl_min_protocol_version",
    "ssl_max_protocol_version",
)


def ssl_mode_option(query: Mapping[str, Any]) -> str | None:
    """The libpq TLS mode a PostgreSQL URL's options ask for, or None.

    ``sslmode`` is libpq's spelling and ``ssl`` asyncpg's. Two that differ
    are refused: honouring either could drop a check the other asked for.
    ValueError names the option and never repeats the URL, which holds the
    password.
    """

    modes = set()
    for name in ("sslmode", "ssl"):
        value = query.get(name)
        if value is None:
            continue
        mode = value
        if name == "ssl" and isinstance(value, str):
            mode = {
                "true": "require",
                "1": "require",
                "false": "disable",
                "0": "disable",
            }.get(value.lower(), value.lower())
        if not isinstance(mode, str) or mode not in LIBPQ_SSL_MODES:
            raise ValueError(
                f"DATABASE_URL option {name} must be one of "
                f"{', '.join(sorted(LIBPQ_SSL_MODES))}"
                + (", true or false" if name == "ssl" else "")
                + ", and given once"
            )
        modes.add(mode)
    if len(modes) > 1:
        raise ValueError("DATABASE_URL options sslmode and ssl contradict each other")
    return modes.pop() if modes else None


def asyncpg_connect_options(url: URL) -> tuple[URL, dict[str, Any]]:
    """``url`` and the ``connect_args`` its libpq TLS options need for asyncpg.

    asyncpg takes ``sslmode`` and the certificate files only inside a
    connection string, while SQLAlchemy hands it each option by name, which
    it refuses (``unexpected keyword argument 'sslmode'``). The meaning stays
    libpq's: ``verify-ca`` and ``verify-full`` need a root certificate
    (``sslrootcert``, ``PGSSLROOTCERT`` or ``~/.postgresql/root.crt``) and do
    not connect without one, and ``sslrootcert=system`` checks against the
    system's authorities, always with the host name. What asyncpg cannot do
    (``channel_binding=require``) is refused instead of left out.
    """

    if url.get_backend_name() != "postgresql" or url.get_driver_name() != "asyncpg":
        return url, {}
    query = dict(url.query)
    mode = ssl_mode_option(query)
    query.pop("sslmode", None)
    if mode is not None:
        query["ssl"] = mode
    if query.pop("channel_binding", "prefer") not in ("prefer", "disable"):
        raise ValueError(
            "DATABASE_URL option channel_binding=require cannot be honoured: the "
            "application's driver (asyncpg) has no channel binding. Leave it out; "
            "sslmode=verify-full checks that the server is the right one"
        )
    connect_args: dict[str, Any] = {}
    if query.get("sslrootcert") == "system":
        if mode not in (None, "verify-full"):
            raise ValueError(
                "DATABASE_URL option sslrootcert=system needs sslmode=verify-full"
            )
        del query["sslrootcert"]
        query.pop("ssl", None)
        connect_args["ssl"] = ssl.create_default_context()
    files = {name: query.pop(name) for name in _DSN_ONLY_TLS_OPTIONS if name in query}
    if files:
        # Host, user and the rest come by name and win over this string.
        connect_args["dsn"] = "postgresql://?" + urlencode(files, doseq=True)
    return url.set(query=query), connect_args


def create_async_session_bundle(
    database_url: str | URL,
    *,
    config: EngineConfig | None = None,
    session_class: type[AsyncSession] = AsyncSession,
    expire_on_commit: bool = False,
) -> AsyncSessionBundle:
    """Create one configured async engine/session pair.

    PostgreSQL and other server databases receive a bounded, pre-pinged pool.
    PostgreSQL connections also get the configured session timeouts, set once
    per new connection. A PostgreSQL URL may carry libpq's TLS options
    (``?sslmode=require``), as the migrations' does. SQLite keeps its dialect-selected pool and can enable
    foreign-key enforcement on every connection. Applications own the bundle
    lifetime and should call :meth:`AsyncSessionBundle.dispose` during
    shutdown.
    """

    resolved = config or EngineConfig()
    url, connect_args = asyncpg_connect_options(make_url(database_url))
    is_sqlite = url.get_backend_name() == "sqlite"

    engine_options: dict[str, object] = {
        "echo": resolved.echo,
        "hide_parameters": resolved.hide_parameters,
        "pool_pre_ping": resolved.pool_pre_ping,
    }
    if connect_args:
        engine_options["connect_args"] = connect_args
    if not is_sqlite:
        engine_options.update(
            pool_size=resolved.pool_size,
            max_overflow=resolved.max_overflow,
            pool_timeout=resolved.pool_timeout_seconds,
        )
        if resolved.pool_recycle_seconds is not None:
            engine_options["pool_recycle"] = resolved.pool_recycle_seconds

    engine = create_async_engine(url, **engine_options)
    if resolved.hide_parameters:
        hide_refused_rows(engine.sync_engine)
    session_settings = _postgresql_session_settings(resolved)
    if url.get_backend_name() == "postgresql" and session_settings:
        event.listen(
            engine.sync_engine,
            "connect",
            _session_settings_listener(session_settings),
        )
    if is_sqlite and resolved.sqlite_foreign_keys:
        event.listen(
            engine.sync_engine,
            "connect",
            _enable_sqlite_foreign_keys,
        )
    elif resolved.pool_pressure is not None:
        install_pool_pressure_logging(
            engine,
            pool_size=resolved.pool_size,
            max_overflow=resolved.max_overflow,
            config=resolved.pool_pressure,
        )
    if is_sqlite:
        _nest_sqlite_savepoints(engine.sync_engine)

    session_factory = async_sessionmaker(
        engine,
        expire_on_commit=expire_on_commit,
        class_=session_class,
    )
    return AsyncSessionBundle(
        engine=engine,
        session_factory=session_factory,
    )
