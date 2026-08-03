"""Notes persistence ports and transaction boundary."""

from typing import Protocol

from inator_backend_kit.uow import UnitOfWork

from ..domain.notes import Note


class NoteRepository(Protocol):
    async def by_title(self, title: str) -> Note | None: ...

    async def add(self, note: Note) -> None: ...


class NoteUnitOfWork(UnitOfWork, Protocol):
    notes: NoteRepository


__all__ = ["NoteRepository", "NoteUnitOfWork"]
