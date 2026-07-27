from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from inator_backend_kit.database import (
    EngineConfig,
    create_async_session_bundle,
)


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
