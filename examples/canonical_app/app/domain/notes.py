"""Notes domain objects; no framework or persistence imports."""

from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True, slots=True)
class Note:
    id: UUID
    workspace_id: UUID
    title: str


__all__ = ["Note"]
