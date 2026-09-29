"""Models shared by the workspace parent-guard and statement-scope tests.

None of the child tables has a composite ``(id, workspace_id)`` foreign key,
so the database accepts a child whose parent sits in another workspace: the
guard and the statement scope are the only defence the tests exercise.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import String, insert
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from inator_backend_kit.models import (
    UUIDv7PrimaryKeyMixin,
    WorkspaceMixin,
    WorkspaceOwnedMixin,
    uuid7_foreign_key,
)


class Base(DeclarativeBase):
    pass


class Workspace(WorkspaceMixin, Base):
    __tablename__ = "workspaces"


class Project(UUIDv7PrimaryKeyMixin, WorkspaceOwnedMixin, Base):
    __tablename__ = "projects"

    name: Mapped[str] = mapped_column(String(64))
    tasks: Mapped[list[Task]] = relationship(back_populates="project")


class Task(UUIDv7PrimaryKeyMixin, WorkspaceOwnedMixin, Base):
    __tablename__ = "tasks"

    project_id: Mapped[UUID] = uuid7_foreign_key("projects.id")
    title: Mapped[str] = mapped_column(String(64))
    project: Mapped[Project] = relationship(back_populates="tasks")


class Assignment(UUIDv7PrimaryKeyMixin, WorkspaceOwnedMixin, Base):
    """A child with two parents that may disagree."""

    __tablename__ = "assignments"

    task_id: Mapped[UUID] = uuid7_foreign_key("tasks.id")
    project_id: Mapped[UUID | None] = uuid7_foreign_key("projects.id", nullable=True)
    task: Mapped[Task] = relationship()


class Tag(UUIDv7PrimaryKeyMixin, Base):
    """Workspace column without the mixin; ``NULL`` marks a global tag."""

    __tablename__ = "tags"

    workspace_id: Mapped[UUID | None] = uuid7_foreign_key(
        "workspaces.id", nullable=True
    )
    name: Mapped[str] = mapped_column(String(64))


def seed_rows(model: type[Base], *rows: dict[str, Any]) -> Any:
    """A Core insert, which no ORM listener sees: corrupt rows included."""

    return insert(model).values(list(rows))
