"""Notes request and response contracts."""

from typing import Annotated
from uuid import UUID

from inator_backend_kit.application_models import (
    OrmResponseModel,
    StrictRequestModel,
)
from inator_backend_kit.validation import bounded_string


class CreateNoteIn(StrictRequestModel):
    title: Annotated[str, bounded_string(min_length=1, max_length=128)]


class NoteOut(OrmResponseModel):
    id: UUID
    workspace_id: UUID
    title: str


__all__ = ["CreateNoteIn", "NoteOut"]
