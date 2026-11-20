"""Every table with a workspace column is scoped or declared global."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Column, ForeignKey, String, Table, Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.models import (
    UUIDv7AuthUserMixin,
    UUIDv7PrimaryKeyMixin,
    UUIDv7WorkspaceMembershipMixin,
    WorkspaceMixin,
    WorkspaceOwnedMixin,
    uuid7_foreign_key,
)
from inator_backend_kit.workspace_testing import find_unscoped_workspace_tables


class Base(DeclarativeBase):
    pass


class Workspace(WorkspaceMixin, Base):
    __tablename__ = "workspaces"


class Note(UUIDv7PrimaryKeyMixin, WorkspaceOwnedMixin, Base):
    __tablename__ = "notes"

    title: Mapped[str] = mapped_column(String(64))


class Membership(UUIDv7WorkspaceMembershipMixin, Base):
    __tablename__ = "memberships"

    user_id: Mapped[UUID] = mapped_column(Uuid)


class Attachment(UUIDv7PrimaryKeyMixin, Base):
    """A new table that forgot the mixin."""

    __tablename__ = "attachments"

    workspace_id: Mapped[UUID] = uuid7_foreign_key("workspaces.id")


audit_log = Table(
    "audit_log",
    Base.metadata,
    Column("id", Uuid, primary_key=True),
    Column("workspace_id", Uuid, ForeignKey("workspaces.id")),
)

DECLARED = {
    "memberships": "kit auth model; the workspace resolver checks it",
    "audit_log": "written by triggers, read only by operators",
}


def test_a_table_that_forgot_the_mixin_is_reported() -> None:
    problems = find_unscoped_workspace_tables(Base, global_tables=DECLARED)

    assert len(problems) == 1, problems
    assert problems[0].startswith("attachments: Attachment has workspace_id")


def test_declaring_it_global_with_a_reason_clears_it() -> None:
    declared = {**DECLARED, "attachments": "shared across workspaces"}

    assert find_unscoped_workspace_tables(Base, global_tables=declared) == []


def test_undeclared_auth_and_core_tables_are_reported() -> None:
    problems = find_unscoped_workspace_tables(
        Base, global_tables={"attachments": "shared"}
    )

    by_table = {p.split(":")[0]: p for p in problems}
    assert sorted(by_table) == ["audit_log", "memberships"]
    assert "no mapped model" in by_table["audit_log"]
    assert "Membership has workspace_id" in by_table["memberships"]


def test_declarations_need_a_reason_and_must_not_go_stale() -> None:
    problems = find_unscoped_workspace_tables(
        Base,
        global_tables={
            **DECLARED,
            "attachments": "  ",
            "notes": "was global once",
            "dropped_table": "removed in 0.4",
        },
    )

    assert sorted(problems) == sorted(
        [
            "attachments: declared global without a reason",
            "notes: declared global but every model of it is scoped by "
            "WorkspaceOwnedMixin; drop the declaration",
            "dropped_table: declared global but there is no table of that "
            "name with workspace_id; drop the declaration",
        ]
    )


def test_a_table_that_reaches_a_workspace_under_another_column_name_is_reported() -> None:
    class OtherBase(DeclarativeBase):
        pass

    class Space(WorkspaceMixin, OtherBase):
        __tablename__ = "workspaces"

    class Transfer(UUIDv7PrimaryKeyMixin, OtherBase):
        __tablename__ = "transfers"
        source_workspace_id: Mapped[UUID] = uuid7_foreign_key("workspaces.id")

    class Share(UUIDv7PrimaryKeyMixin, OtherBase):
        __tablename__ = "shares"
        owner_workspace: Mapped[UUID] = uuid7_foreign_key("workspaces.id")

    class Move(UUIDv7PrimaryKeyMixin, WorkspaceOwnedMixin, OtherBase):
        """Scoped by its own workspace_id; the second reference is data."""

        __tablename__ = "moves"
        target_workspace_id: Mapped[UUID] = uuid7_foreign_key("workspaces.id")

    problems = find_unscoped_workspace_tables(OtherBase)

    by_table = {p.split(":")[0]: p for p in problems}
    assert sorted(by_table) == ["shares", "transfers"]
    assert "source_workspace_id" in by_table["transfers"]
    assert "owner_workspace" in by_table["shares"]
    assert find_unscoped_workspace_tables(
        OtherBase, global_tables={"transfers": "an operator's ledger", "shares": "public links"}
    ) == []


def test_another_marker_class_and_field_name_are_honoured() -> None:
    class OtherBase(DeclarativeBase):
        pass

    class Tenanted:
        pass

    class Doc(UUIDv7PrimaryKeyMixin, Tenanted, OtherBase):
        __tablename__ = "docs"
        tenant_id: Mapped[UUID] = mapped_column(Uuid)

    class Loose(UUIDv7PrimaryKeyMixin, OtherBase):
        __tablename__ = "loose"
        tenant_id: Mapped[UUID] = mapped_column(Uuid)

    problems = find_unscoped_workspace_tables(
        OtherBase.registry, owned_mixin=Tenanted, workspace_field="tenant_id"
    )

    assert [p.split(":")[0] for p in problems] == ["loose"]


def test_the_kit_users_default_workspace_pointer_needs_no_declaration() -> None:
    class OtherBase(DeclarativeBase):
        pass

    class Space(WorkspaceMixin, OtherBase):
        __tablename__ = "workspaces"

    class User(UUIDv7AuthUserMixin, OtherBase):
        __tablename__ = "users"
        default_workspace_id: Mapped[UUID | None] = mapped_column(
            Uuid, ForeignKey("workspaces.id"), nullable=True
        )

    class Profile(UUIDv7PrimaryKeyMixin, OtherBase):
        """Not the kit's auth user: the same column name is still reported."""

        __tablename__ = "profiles"
        default_workspace_id: Mapped[UUID] = uuid7_foreign_key("workspaces.id")

    problems = find_unscoped_workspace_tables(OtherBase)
    assert [p.split(":")[0] for p in problems] == ["profiles"]
    assert "default_workspace_id" in problems[0]

    stale = find_unscoped_workspace_tables(
        OtherBase,
        global_tables={"profiles": "an operator view", "users": "default pointer"},
    )
    assert stale == [
        "users: declared global, but its only reference to workspaces is the "
        "kit's default_workspace_id, which needs no declaration; drop the "
        "declaration"
    ]


def test_another_workspace_reference_on_the_users_table_is_still_reported() -> None:
    class OtherBase(DeclarativeBase):
        pass

    class Space(WorkspaceMixin, OtherBase):
        __tablename__ = "workspaces"

    class User(UUIDv7AuthUserMixin, OtherBase):
        __tablename__ = "users"
        default_workspace_id: Mapped[UUID | None] = mapped_column(
            Uuid, ForeignKey("workspaces.id"), nullable=True
        )
        billing_workspace_id: Mapped[UUID | None] = mapped_column(
            Uuid, ForeignKey("workspaces.id"), nullable=True
        )

    problems = find_unscoped_workspace_tables(OtherBase)
    assert len(problems) == 1, problems
    assert problems[0].startswith("users: references workspaces through ")
    assert "billing_workspace_id" in problems[0]
    assert "default_workspace_id" not in problems[0]
