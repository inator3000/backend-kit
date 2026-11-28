"""The account and workspace picture tables, without the HTTP side.

The mixins an application's ``UserAvatar`` and ``WorkspaceAvatar`` models are
built on, and the largest picture their CHECK constraint allows. Nothing here
loads FastAPI, so an application layer that imports its ORM models stays
transport-free; :mod:`inator_backend_kit.avatars` and
:mod:`inator_backend_kit.workspace_avatars` (the routers) export the same
names.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, ClassVar
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, LargeBinary, String
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from .models import integer_foreign_key, timestamp_now, uuid7_foreign_key

# The largest stored picture (a database constraint; a 256 px WebP is ~10-30 KB).
AVATAR_MAX_STORED_BYTES = 256 * 1024


class _UserAvatarFieldsMixin:
    # The picture as served: ``AVATAR_EDGE`` square WebP, no metadata.
    image: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    # Of ``image``; its first ``AVATAR_VERSION_LENGTH`` characters are the URL's version.
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=timestamp_now()
    )

    @declared_attr.directive
    def __table_args__(cls) -> tuple[Any, ...]:
        return (
            CheckConstraint(
                f"length(image) BETWEEN 1 AND {AVATAR_MAX_STORED_BYTES}",
                name=f"ck_{cls.__tablename__}_image_size",
            ),
        )


class UUIDv7UserAvatarMixin(_UserAvatarFieldsMixin):
    """The avatar of a UUIDv7-ID user: one row per account, gone with it."""

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def user_id(cls) -> Mapped[UUID]:
        return uuid7_foreign_key(
            f"{cls.__user_table__}.id", ondelete="CASCADE", primary_key=True
        )


class IntegerUserAvatarMixin(_UserAvatarFieldsMixin):
    """The avatar of an integer-ID user: one row per account, gone with it."""

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def user_id(cls) -> Mapped[int]:
        return integer_foreign_key(
            f"{cls.__user_table__}.id", ondelete="CASCADE", primary_key=True
        )


class WorkspaceAvatarMixin(_UserAvatarFieldsMixin):
    """The picture of a workspace: one row per workspace, gone with it."""

    __workspace_table__: ClassVar[str] = "workspaces"

    @declared_attr
    def workspace_id(cls) -> Mapped[UUID]:
        return uuid7_foreign_key(
            f"{cls.__workspace_table__}.id", ondelete="CASCADE", primary_key=True
        )


__all__ = [
    "AVATAR_MAX_STORED_BYTES",
    "IntegerUserAvatarMixin",
    "UUIDv7UserAvatarMixin",
    "WorkspaceAvatarMixin",
]
