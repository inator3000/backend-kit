"""One-call HTTP adapter for notes."""

from fastapi import APIRouter

from ...application import notes as note_commands
from ...contracts.notes import CreateNoteIn, NoteOut
from ..dependencies import NoteUnitOfWorkDependency, OperationContextDependency


router = APIRouter(prefix="/api/notes", tags=["notes"])


@router.post("", response_model=NoteOut)
async def create_note(
    payload: CreateNoteIn,
    context: OperationContextDependency,
    uow: NoteUnitOfWorkDependency,
) -> NoteOut:
    return await note_commands.create_note(payload, context=context, uow=uow)


__all__ = ["router"]
