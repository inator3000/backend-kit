"""``owned_row_or_error`` and ``workspace_owned_row_or_error`` against a real
database: a row is found only for its owner (or workspace); another's row is
the same "not found" as a missing one."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import Integer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.persistence_core import (
    owned_row_or_error,
    workspace_owned_row_or_error,
)


class Base(DeclarativeBase):
    pass


class Note(Base):
    __tablename__ = "notes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer)
    workspace_id: Mapped[int] = mapped_column(Integer)


class NotFound(Exception):
    pass


MINE, THEIRS = 1, 2


@pytest_asyncio.fixture
async def db(tmp_path: Path) -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'notes.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        session.add_all(
            [
                Note(id=10, user_id=MINE, workspace_id=MINE),
                Note(id=20, user_id=THEIRS, workspace_id=THEIRS),
            ]
        )
        await session.commit()
        yield session
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_row_is_found_for_its_owner_only(db: AsyncSession) -> None:
    mine = await owned_row_or_error(db, Note, "10", MINE, error_factory=NotFound)

    assert mine.id == 10
    with pytest.raises(NotFound, match="Note not found"):
        await owned_row_or_error(db, Note, "20", MINE, error_factory=NotFound)
    with pytest.raises(NotFound, match="Note not found"):
        await owned_row_or_error(db, Note, "30", MINE, error_factory=NotFound)


@pytest.mark.asyncio
async def test_a_row_is_found_in_its_workspace_only(db: AsyncSession) -> None:
    mine = await workspace_owned_row_or_error(db, Note, "10", MINE, error_factory=NotFound)

    assert mine.id == 10
    with pytest.raises(NotFound, match="Note not found"):
        await workspace_owned_row_or_error(db, Note, "20", MINE, error_factory=NotFound)
