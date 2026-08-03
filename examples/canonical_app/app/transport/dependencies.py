"""FastAPI dependencies that construct scalar context and app-owned ports."""

from typing import Annotated
from uuid import UUID

from fastapi import Depends
from inator_backend_kit.context import OperationContext

from ..infrastructure.notes import InMemoryNoteUnitOfWork
from ..ports.notes import NoteUnitOfWork


NOTE_STORE = {}


async def verified_operation_context() -> OperationContext:
    # A real app derives these scalars after JWT/API-token and workspace checks.
    return OperationContext(
        actor_id=1,
        workspace_id=UUID("0198a706-4990-72e7-8902-a1f274f84be8"),
        role="owner",
        auth_kind="jwt",
    )


async def note_uow() -> NoteUnitOfWork:
    return InMemoryNoteUnitOfWork(NOTE_STORE)


OperationContextDependency = Annotated[
    OperationContext,
    Depends(verified_operation_context),
]
NoteUnitOfWorkDependency = Annotated[NoteUnitOfWork, Depends(note_uow)]


__all__ = [
    "NOTE_STORE",
    "NoteUnitOfWorkDependency",
    "OperationContextDependency",
    "note_uow",
    "verified_operation_context",
]
