"""Notes commands; the top-level handler owns the transaction."""

from uuid import uuid4

from inator_backend_kit.context import OperationContext
from inator_backend_kit.errors import ConflictError

from ..contracts.notes import CreateNoteIn, NoteOut
from ..domain.notes import Note
from ..ports.notes import NoteUnitOfWork


async def create_note(
    payload: CreateNoteIn,
    *,
    context: OperationContext,
    uow: NoteUnitOfWork,
) -> NoteOut:
    async with uow:
        if await uow.notes.by_title(payload.title) is not None:
            raise ConflictError(
                "note.title_conflict",
                "A note with this title already exists",
                params={"title": payload.title},
            )
        note = Note(
            id=uuid4(),
            workspace_id=context.workspace_id,
            title=payload.title,
        )
        await uow.notes.add(note)
        await uow.commit()
    return NoteOut.model_validate(note)


__all__ = ["create_note"]
