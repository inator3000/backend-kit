from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.uow import (
    SQLAlchemyUnitOfWork,
    SQLAlchemyUnitOfWorkFactory,
    UnitOfWork,
    close_clean_read_transaction,
)


class Base(DeclarativeBase):
    pass


class Note(Base):
    __tablename__ = "notes"

    title: Mapped[str] = mapped_column(primary_key=True)


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.execute(text("CREATE TABLE notes (title TEXT NOT NULL)"))
    async with factory() as value:
        yield value
    await engine.dispose()


@pytest.mark.asyncio
async def test_sqlalchemy_uow_commits_once_without_owning_session(session) -> None:
    uow = SQLAlchemyUnitOfWork(session)
    assert isinstance(uow, UnitOfWork)

    async with uow:
        await session.execute(text("INSERT INTO notes (title) VALUES ('committed')"))
        await uow.commit()

    assert uow.committed is True
    assert (await session.scalar(text("SELECT COUNT(*) FROM notes"))) == 1
    with pytest.raises(RuntimeError, match="already complete"):
        await uow.commit()


@pytest.mark.asyncio
async def test_sqlalchemy_uow_rolls_back_clean_uncommitted_exit(session) -> None:
    async with SQLAlchemyUnitOfWork(session):
        await session.execute(text("INSERT INTO notes (title) VALUES ('rolled back')"))

    assert (await session.scalar(text("SELECT COUNT(*) FROM notes"))) == 0


@pytest.mark.asyncio
async def test_sqlalchemy_uow_rolls_back_exception_and_preserves_it(session) -> None:
    with pytest.raises(RuntimeError, match="application failure"):
        async with SQLAlchemyUnitOfWork(session):
            await session.execute(
                text("INSERT INTO notes (title) VALUES ('rolled back')")
            )
            raise RuntimeError("application failure")

    assert (await session.scalar(text("SELECT COUNT(*) FROM notes"))) == 0


@pytest.mark.asyncio
async def test_sqlalchemy_uow_cannot_be_reentered(session) -> None:
    uow = SQLAlchemyUnitOfWork(session)
    async with uow:
        await uow.rollback()
    with pytest.raises(RuntimeError, match="entered more than once"):
        async with uow:
            pass


@pytest.mark.asyncio
async def test_sqlalchemy_uow_rejects_completion_before_enter(session) -> None:
    uow = SQLAlchemyUnitOfWork(session)
    with pytest.raises(RuntimeError, match="must be entered"):
        await uow.commit()
    with pytest.raises(RuntimeError, match="must be entered"):
        await uow.rollback()


@pytest.mark.asyncio
async def test_exception_after_commit_does_not_roll_back_completed_uow(
    session,
    monkeypatch,
) -> None:
    rollback_calls = 0
    original_rollback = session.rollback

    async def tracked_rollback() -> None:
        nonlocal rollback_calls
        rollback_calls += 1
        await original_rollback()

    monkeypatch.setattr(session, "rollback", tracked_rollback)
    with pytest.raises(RuntimeError, match="after commit"):
        async with SQLAlchemyUnitOfWork(session) as uow:
            await session.execute(
                text("INSERT INTO notes (title) VALUES ('committed')")
            )
            await uow.commit()
            raise RuntimeError("after commit")

    assert rollback_calls == 0
    assert (await session.scalar(text("SELECT COUNT(*) FROM notes"))) == 1


@pytest.mark.asyncio
async def test_post_commit_autobegin_work_is_rolled_back_on_exit(session) -> None:
    async with SQLAlchemyUnitOfWork(session) as uow:
        await session.execute(text("INSERT INTO notes (title) VALUES ('committed')"))
        await uow.commit()
        await session.execute(text("INSERT INTO notes (title) VALUES ('escaped')"))

    assert session.in_transaction() is False
    await session.commit()
    assert (
        await session.scalars(text("SELECT title FROM notes ORDER BY title"))
    ).all() == ["committed"]


def test_sqlalchemy_uow_rejects_non_session_objects() -> None:
    with pytest.raises(TypeError, match="AsyncSession"):
        SQLAlchemyUnitOfWork(object())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_existing_session_factory_returns_fresh_uows(session) -> None:
    factory = SQLAlchemyUnitOfWorkFactory(session)

    first = factory()
    second = factory()

    assert isinstance(first, SQLAlchemyUnitOfWork)
    assert isinstance(second, SQLAlchemyUnitOfWork)
    assert first is not second
    assert first.session is session
    assert second.session is session


def test_existing_session_factory_rejects_non_session_objects() -> None:
    with pytest.raises(TypeError, match="AsyncSession"):
        SQLAlchemyUnitOfWorkFactory(object())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_close_clean_read_transaction_releases_autobegin(session) -> None:
    await session.scalar(text("SELECT COUNT(*) FROM notes"))
    assert session.in_transaction() is True

    await close_clean_read_transaction(session)

    assert session.in_transaction() is False


@pytest.mark.asyncio
async def test_close_clean_read_transaction_refuses_pending_mutations(session) -> None:
    session.add(Note(title="pending"))

    with pytest.raises(RuntimeError, match="external provider boundary"):
        await close_clean_read_transaction(
            session,
            pending_message="external provider boundary has pending mutations",
        )

    assert session.new


@pytest.mark.asyncio
async def test_close_clean_read_transaction_is_idle_safe(session, monkeypatch) -> None:
    rollback = AsyncMock()
    monkeypatch.setattr(session, "rollback", rollback)

    await close_clean_read_transaction(session)

    rollback.assert_not_awaited()
