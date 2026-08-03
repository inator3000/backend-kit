"""Transport-neutral unit-of-work contract and SQLAlchemy adapter."""

from __future__ import annotations

from types import TracebackType
from typing import Protocol, Self, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession


@runtime_checkable
class UnitOfWork(Protocol):
    """Transaction boundary owned by one top-level application command."""

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


class SQLAlchemyUnitOfWork:
    """One-commit unit of work around an application-owned ``AsyncSession``.

    The adapter never closes the supplied session and never translates
    SQLAlchemy exceptions.  An exception or a clean exit without ``commit``
    rolls back pending work.  Repositories may use ``session`` while command
    handlers depend only on the ``UnitOfWork`` operations they need.
    """

    def __init__(self, session: AsyncSession) -> None:
        if not isinstance(session, AsyncSession):
            raise TypeError("session must be an AsyncSession")
        self.session = session
        self._entered = False
        self._completed = False
        self._committed = False

    @property
    def committed(self) -> bool:
        return self._committed

    async def __aenter__(self) -> Self:
        if self._entered:
            raise RuntimeError("Unit of work cannot be entered more than once")
        self._entered = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc, traceback
        if not self._completed:
            await self.rollback()
            return

        # ``AsyncSession`` autobegins a new transaction after a successful
        # commit/rollback as soon as application code performs more database
        # work.  A completed UoW must not allow that later work to escape into
        # the request-scoped session and be committed by a subsequent owner.
        # The completed transaction itself is already durable and cannot be
        # undone; this rollback only closes work opened after completion.
        if self.session.in_transaction():
            await self.session.rollback()

    async def commit(self) -> None:
        self._require_entered()
        if self._completed:
            raise RuntimeError("Unit of work is already complete")
        await self.session.commit()
        self._completed = True
        self._committed = True

    async def rollback(self) -> None:
        self._require_entered()
        if self._completed:
            return
        await self.session.rollback()
        self._completed = True

    def _require_entered(self) -> None:
        if not self._entered:
            raise RuntimeError("Unit of work must be entered before completion")


__all__ = ["SQLAlchemyUnitOfWork", "UnitOfWork"]
