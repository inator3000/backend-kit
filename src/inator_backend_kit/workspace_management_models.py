"""The workspace invite table, without the HTTP side.

The mixins an application's ``WorkspaceInvite`` model is built on. Nothing
here loads FastAPI, so an application layer that imports its ORM models stays
transport-free; :mod:`inator_backend_kit.workspace_management` (the routes)
exports the same names.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, ClassVar

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from .models import (
    UUIDv7PrimaryKeyMixin,
    integer_foreign_key,
    timestamp_now,
    uuid7_foreign_key,
)

INVITE_NOTE_MAX = 128


class _WorkspaceInviteFieldsMixin(UUIDv7PrimaryKeyMixin):
    """A link that lets one existing account join a workspace, once. Only the
    code's SHA-256 is kept. Pending until used, revoked or past
    ``expires_at``. Looked up by its code from outside the workspace, so the
    table is not workspace-scoped for the isolation probe (list it among the
    application's unscoped tables). The application adds its role CHECK
    (``role IN ('editor', 'viewer')``) in ``__table_args__``."""

    __workspace_table__: ClassVar[str] = "workspaces"
    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def workspace_id(cls) -> Mapped[Any]:
        return uuid7_foreign_key(
            f"{cls.__workspace_table__}.id", ondelete="CASCADE", index=True
        )

    code_hash: Mapped[str] = mapped_column(String(64), unique=True)
    role: Mapped[str] = mapped_column(String(16))
    note: Mapped[str | None] = mapped_column(String(INVITE_NOTE_MAX), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=timestamp_now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class UUIDv7UserWorkspaceInviteMixin(_WorkspaceInviteFieldsMixin):
    """Workspace invite whose accounts have UUID IDs."""

    @declared_attr
    def created_by_user_id(cls) -> Mapped[Any]:
        return uuid7_foreign_key(
            f"{cls.__user_table__}.id", ondelete="SET NULL", nullable=True
        )

    @declared_attr
    def used_by_user_id(cls) -> Mapped[Any]:
        return uuid7_foreign_key(
            f"{cls.__user_table__}.id", ondelete="SET NULL", nullable=True
        )


class IntegerUserWorkspaceInviteMixin(_WorkspaceInviteFieldsMixin):
    """Workspace invite whose accounts have integer IDs."""

    @declared_attr
    def created_by_user_id(cls) -> Mapped[Any]:
        return integer_foreign_key(
            f"{cls.__user_table__}.id", ondelete="SET NULL", nullable=True
        )

    @declared_attr
    def used_by_user_id(cls) -> Mapped[Any]:
        return integer_foreign_key(
            f"{cls.__user_table__}.id", ondelete="SET NULL", nullable=True
        )


__all__ = [
    "INVITE_NOTE_MAX",
    "IntegerUserWorkspaceInviteMixin",
    "UUIDv7UserWorkspaceInviteMixin",
]
