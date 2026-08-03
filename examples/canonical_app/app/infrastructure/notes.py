"""Small in-memory adapter used by the executable example."""

from types import TracebackType
from typing import Self
from uuid import UUID

from ..domain.notes import Note


class InMemoryNoteRepository:
    def __init__(self, committed: dict[UUID, Note], staged: dict[UUID, Note]) -> None:
        self._committed = committed
        self._staged = staged

    async def by_title(self, title: str) -> Note | None:
        return next(
            (
                note
                for note in (*self._committed.values(), *self._staged.values())
                if note.title == title
            ),
            None,
        )

    async def add(self, note: Note) -> None:
        self._staged[note.id] = note


class InMemoryNoteUnitOfWork:
    def __init__(self, store: dict[UUID, Note]) -> None:
        self._store = store
        self._staged: dict[UUID, Note] = {}
        self.notes = InMemoryNoteRepository(store, self._staged)
        self._entered = False
        self._complete = False

    async def __aenter__(self) -> Self:
        if self._entered:
            raise RuntimeError("unit of work cannot be reused")
        self._entered = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc, traceback
        if exc_type is not None or not self._complete:
            await self.rollback()

    async def commit(self) -> None:
        if self._complete:
            raise RuntimeError("unit of work is already complete")
        self._store.update(self._staged)
        self._staged.clear()
        self._complete = True

    async def rollback(self) -> None:
        self._staged.clear()
        self._complete = True


__all__ = ["InMemoryNoteRepository", "InMemoryNoteUnitOfWork"]
