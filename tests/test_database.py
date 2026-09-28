from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import inator_backend_kit.database as database_module
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from inator_backend_kit.database import (
    AsyncDatabaseRegistry,
    EngineConfig,
    create_async_session_bundle,
)
from inator_backend_kit.database_observability import PoolPressureConfig


class _ContextSession(AsyncSession):
    pass


def test_engine_config_rejects_invalid_pool_values() -> None:
    with pytest.raises(ValueError, match="pool_size"):
        EngineConfig(pool_size=0)
    with pytest.raises(ValueError, match="max_overflow"):
        EngineConfig(max_overflow=-1)
    with pytest.raises(ValueError, match="pool_timeout_seconds"):
        EngineConfig(pool_timeout_seconds=0)
    with pytest.raises(ValueError, match="pool_recycle_seconds"):
        EngineConfig(pool_recycle_seconds=-1)


@pytest.mark.parametrize(
    "field",
    ["statement_timeout_seconds", "idle_in_transaction_session_timeout_seconds"],
)
@pytest.mark.parametrize(
    "value", [0, -1, float("nan"), float("inf"), True, "60", 2_147_484]
)
def test_engine_config_rejects_invalid_session_timeouts(
    field: str, value: object
) -> None:
    # 0 means "no timeout" to PostgreSQL; None is the way to say that.
    with pytest.raises(ValueError, match=field):
        EngineConfig(**{field: value})


def test_engine_config_accepts_the_largest_postgresql_session_timeout() -> None:
    EngineConfig(
        statement_timeout_seconds=2_147_483,
        idle_in_transaction_session_timeout_seconds=2_147_483.647,
    )


@pytest.mark.asyncio
async def test_sqlite_ignores_session_timeouts() -> None:
    bundle = create_async_session_bundle(
        "sqlite+aiosqlite:///:memory:",
        config=EngineConfig(
            statement_timeout_seconds=1,
            idle_in_transaction_session_timeout_seconds=1,
        ),
    )
    try:
        async with bundle.session_factory() as session:
            assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
    finally:
        await bundle.dispose()


@pytest.mark.asyncio
async def test_database_registry_reuses_urls_and_disposes_every_bundle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[MagicMock] = []

    def create(*_args: object, **_kwargs: object) -> MagicMock:
        bundle = MagicMock()
        bundle.dispose = AsyncMock()
        created.append(bundle)
        return bundle

    monkeypatch.setattr(database_module, "create_async_session_bundle", create)
    observed: list[MagicMock] = []
    registry = AsyncDatabaseRegistry(on_create=observed.append)

    first = registry.get("sqlite+aiosqlite:///:memory:")
    assert registry.get("sqlite+aiosqlite:///:memory:") is first
    second = registry.get("sqlite+aiosqlite:///secondary.db")

    assert created == [first, second]
    assert observed == created
    await registry.dispose()
    first.dispose.assert_awaited_once()
    second.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_session_bundle_enables_sqlite_foreign_keys() -> None:
    bundle = create_async_session_bundle("sqlite+aiosqlite:///:memory:")
    try:
        async with bundle.engine.begin() as connection:
            await connection.execute(
                text("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
            )
            await connection.execute(
                text(
                    "CREATE TABLE child ("
                    "id INTEGER PRIMARY KEY, "
                    "parent_id INTEGER NOT NULL REFERENCES parent(id)"
                    ")"
                )
            )

        with pytest.raises(IntegrityError):
            async with bundle.session_factory() as session:
                await session.execute(
                    text("INSERT INTO child (id, parent_id) VALUES (1, 999)")
                )
                await session.commit()
    finally:
        await bundle.dispose()


@pytest.mark.asyncio
async def test_session_bundle_supports_custom_session_classes() -> None:
    bundle = create_async_session_bundle(
        "sqlite+aiosqlite:///:memory:",
        session_class=_ContextSession,
    )
    try:
        async with bundle.session_factory() as session:
            assert isinstance(session, _ContextSession)
            assert session.sync_session.expire_on_commit is False
    finally:
        await bundle.dispose()


@pytest.mark.asyncio
async def test_session_bundle_can_disable_sqlite_foreign_keys() -> None:
    bundle = create_async_session_bundle(
        "sqlite+aiosqlite:///:memory:",
        config=EngineConfig(sqlite_foreign_keys=False),
    )
    try:
        async with bundle.engine.connect() as connection:
            enabled = await connection.scalar(text("PRAGMA foreign_keys"))
        assert enabled == 0
    finally:
        await bundle.dispose()


@pytest.mark.asyncio
async def test_session_bundle_can_enable_pool_pressure_observability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    install = MagicMock()
    monkeypatch.setattr(database_module, "create_async_engine", lambda *_a, **_kw: engine)
    monkeypatch.setattr(database_module, "install_pool_pressure_logging", install)
    pressure = PoolPressureConfig(warning_ratio=0.75, recovery_ratio=0.25)

    bundle = create_async_session_bundle(
        "postgresql+asyncpg://database.invalid/app",
        config=EngineConfig(
            pool_size=8,
            max_overflow=4,
            pool_pressure=pressure,
        ),
    )
    try:
        install.assert_called_once_with(
            engine,
            pool_size=8,
            max_overflow=4,
            config=pressure,
        )
    finally:
        await bundle.dispose()
