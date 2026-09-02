"""Shared async SQLAlchemy engine and session construction."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from sqlalchemy import event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from .database_observability import (
    PoolPressureConfig,
    install_pool_pressure_logging,
)


SessionT = TypeVar("SessionT", bound=AsyncSession)


@dataclass(frozen=True, slots=True)
class EngineConfig:
    """Conservative defaults for Inator application database pools."""

    pool_size: int = 20
    max_overflow: int = 10
    pool_timeout_seconds: float = 30.0
    pool_recycle_seconds: int | None = 1800
    pool_pre_ping: bool = True
    echo: bool = False
    hide_parameters: bool = True
    sqlite_foreign_keys: bool = True
    pool_pressure: PoolPressureConfig | None = None

    def __post_init__(self) -> None:
        if self.pool_size < 1:
            raise ValueError("pool_size must be at least 1")
        if self.max_overflow < 0:
            raise ValueError("max_overflow must be non-negative")
        if self.pool_timeout_seconds <= 0:
            raise ValueError("pool_timeout_seconds must be positive")
        if self.pool_recycle_seconds is not None and self.pool_recycle_seconds < 0:
            raise ValueError("pool_recycle_seconds must be non-negative or None")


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


def create_async_session_bundle(
    database_url: str | URL,
    *,
    config: EngineConfig | None = None,
    session_class: type[AsyncSession] = AsyncSession,
    expire_on_commit: bool = False,
) -> AsyncSessionBundle:
    """Create one configured async engine/session pair.

    PostgreSQL and other server databases receive a bounded, pre-pinged pool.
    SQLite keeps its dialect-selected pool and can enable foreign-key
    enforcement on every connection. Applications own the bundle lifetime and
    should call :meth:`AsyncSessionBundle.dispose` during shutdown.
    """

    resolved = config or EngineConfig()
    url = make_url(database_url)
    is_sqlite = url.get_backend_name() == "sqlite"

    engine_options: dict[str, object] = {
        "echo": resolved.echo,
        "hide_parameters": resolved.hide_parameters,
        "pool_pre_ping": resolved.pool_pre_ping,
    }
    if not is_sqlite:
        engine_options.update(
            pool_size=resolved.pool_size,
            max_overflow=resolved.max_overflow,
            pool_timeout=resolved.pool_timeout_seconds,
        )
        if resolved.pool_recycle_seconds is not None:
            engine_options["pool_recycle"] = resolved.pool_recycle_seconds

    engine = create_async_engine(url, **engine_options)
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

    session_factory = async_sessionmaker(
        engine,
        expire_on_commit=expire_on_commit,
        class_=session_class,
    )
    return AsyncSessionBundle(
        engine=engine,
        session_factory=session_factory,
    )
