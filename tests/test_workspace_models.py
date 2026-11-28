"""The workspace invite and picture tables without the HTTP side.

An application's ORM models are imported by its application layer, which
must not load FastAPI (an app's own import-closure rule, moneyinator3000's
``test_fresh_application_import_closure_loads_no_transport_modules``).
``inator_backend_kit.workspace_management_models`` holds the invite mixins and
``inator_backend_kit.avatar_models`` the account and workspace picture mixins;
neither loads a transport. ``workspace_management``, ``workspace_avatars`` and
``avatars`` keep exporting the same names for the router side.
"""

from __future__ import annotations

import json
import subprocess
import sys
from textwrap import dedent

import pytest
from sqlalchemy import CheckConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    avatar_models,
    avatars,
    workspace_avatars,
    workspace_management,
)
from inator_backend_kit import workspace_management_models
from inator_backend_kit.models import UUIDv7PrimaryKeyMixin


def _fresh_import(statement: str) -> list[str]:
    script = dedent(
        f"""
        import json, sys
        {statement}
        print(json.dumps(sorted(
            name for name in sys.modules
            if name.split(".")[0] in {{"fastapi", "starlette"}}
        )))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize(
    "statement",
    [
        "from inator_backend_kit.workspace_management_models import ("
        "IntegerUserWorkspaceInviteMixin, UUIDv7UserWorkspaceInviteMixin)",
        "from inator_backend_kit.avatar_models import ("
        "AVATAR_MAX_STORED_BYTES, IntegerUserAvatarMixin, UUIDv7UserAvatarMixin, "
        "WorkspaceAvatarMixin)",
    ],
)
def test_the_table_mixins_load_no_transport(statement: str) -> None:
    assert _fresh_import(statement) == []


def test_models_on_the_neutral_mixins_are_the_ones_the_routers_read() -> None:
    class Base(DeclarativeBase):
        pass

    class User(UUIDv7PrimaryKeyMixin, Base):
        __tablename__ = "users"
        name: Mapped[str] = mapped_column()

    class Workspace(UUIDv7PrimaryKeyMixin, Base):
        __tablename__ = "workspaces"
        name: Mapped[str] = mapped_column()

    class WorkspaceInvite(
        workspace_management_models.UUIDv7UserWorkspaceInviteMixin, Base
    ):
        __tablename__ = "workspace_invites"

    class WorkspaceAvatar(avatar_models.WorkspaceAvatarMixin, Base):
        __tablename__ = "workspace_avatars"

    class UserAvatar(avatar_models.UUIDv7UserAvatarMixin, Base):
        __tablename__ = "user_avatars"

    # The router side takes the same models: its mixin names are these.
    assert issubclass(
        WorkspaceInvite, workspace_management.UUIDv7UserWorkspaceInviteMixin
    )
    assert issubclass(WorkspaceAvatar, workspace_avatars.WorkspaceAvatarMixin)
    assert issubclass(UserAvatar, avatars.UUIDv7UserAvatarMixin)

    invites = WorkspaceInvite.__table__
    assert {
        "workspace_id",
        "code_hash",
        "role",
        "note",
        "expires_at",
        "used_by_user_id",
    } <= set(invites.c.keys())
    assert invites.c.code_hash.unique
    assert invites.c.note.type.length == workspace_management.INVITE_NOTE_MAX
    pictures = WorkspaceAvatar.__table__
    assert pictures.c.workspace_id.primary_key
    assert {
        constraint.name
        for constraint in pictures.constraints
        if isinstance(constraint, CheckConstraint)
    } == {"ck_workspace_avatars_image_size"}
    assert avatars.AVATAR_MAX_STORED_BYTES == avatar_models.AVATAR_MAX_STORED_BYTES
