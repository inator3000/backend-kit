from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from inator_backend_kit import (
    ApiTokenMixin,
    AuthUserMixin,
    CreatedAtMixin,
    IntegerActorAuditMixin,
    IntegerBrowserSessionMixin,
    IntegerDeletedByMixin,
    IntegerPrimaryKeyMixin,
    IntegerUserWorkspaceMixin,
    IntegerWorkspaceMembershipMixin,
    InviteCodeMixin,
    SoftDeleteMixin,
    UUIDv7ApiTokenMixin,
    UUIDv7ActorAuditMixin,
    UUIDv7AuthUserMixin,
    UUIDv7BrowserSessionMixin,
    UUIDv7DeletedByMixin,
    UUIDv7InviteCodeMixin,
    UUIDv7PrimaryKeyMixin,
    UUIDv7UserWorkspaceMixin,
    UUIDv7WorkspaceMembershipMixin,
    UpdatedAtMixin,
    WorkspaceOwnedMixin,
    entity_id_parser_for_model,
)


class IntegerBase(DeclarativeBase):
    pass


class IntegerUser(AuthUserMixin, IntegerBase):
    __tablename__ = "users"


class IntegerInvite(InviteCodeMixin, IntegerBase):
    __tablename__ = "invite_codes"


class IntegerToken(ApiTokenMixin, IntegerBase):
    __tablename__ = "api_tokens"


class IntegerBrowserSession(IntegerBrowserSessionMixin, IntegerBase):
    __tablename__ = "browser_sessions"


class IntegerWorkspace(IntegerUserWorkspaceMixin, IntegerBase):
    __tablename__ = "workspaces"


class IntegerMembership(IntegerWorkspaceMembershipMixin, IntegerBase):
    __tablename__ = "workspace_memberships"


class IntegerWorkspaceOwned(
    IntegerPrimaryKeyMixin,
    WorkspaceOwnedMixin,
    IntegerActorAuditMixin,
    IntegerDeletedByMixin,
    SoftDeleteMixin,
    IntegerBase,
):
    __tablename__ = "workspace_owned_records"
    name: Mapped[str] = mapped_column()


class UUIDBase(DeclarativeBase):
    pass


class UUIDUser(UUIDv7AuthUserMixin, UUIDBase):
    __tablename__ = "users"


class UUIDInvite(UUIDv7InviteCodeMixin, UUIDBase):
    __tablename__ = "invite_codes"


class UUIDToken(UUIDv7ApiTokenMixin, UUIDBase):
    __tablename__ = "api_tokens"


class UUIDBrowserSession(UUIDv7BrowserSessionMixin, UUIDBase):
    __tablename__ = "browser_sessions"


class UUIDWorkspace(UUIDv7UserWorkspaceMixin, UUIDBase):
    __tablename__ = "workspaces"


class UUIDMembership(UUIDv7WorkspaceMembershipMixin, UUIDBase):
    __tablename__ = "workspace_memberships"


class UUIDTimestamped(
    UUIDv7PrimaryKeyMixin,
    CreatedAtMixin,
    UpdatedAtMixin,
    SoftDeleteMixin,
    UUIDBase,
):
    __tablename__ = "timestamped_records"
    name: Mapped[str] = mapped_column()


class UUIDWorkspaceOwned(
    UUIDv7PrimaryKeyMixin,
    WorkspaceOwnedMixin,
    UUIDv7ActorAuditMixin,
    UUIDv7DeletedByMixin,
    SoftDeleteMixin,
    UUIDBase,
):
    __tablename__ = "workspace_owned_records"
    name: Mapped[str] = mapped_column()


def test_integer_auth_mixins_keep_integer_columns() -> None:
    assert inspect(IntegerUser).columns.id.type.python_type is int
    assert inspect(IntegerInvite).columns.created_by_user_id.type.python_type is int
    assert inspect(IntegerInvite).columns.used_by_user_id.type.python_type is int
    assert inspect(IntegerToken).columns.user_id.type.python_type is int
    assert inspect(IntegerBrowserSession).columns.id.type.python_type is UUID
    assert inspect(IntegerBrowserSession).columns.user_id.type.python_type is int
    assert inspect(IntegerBrowserSession).columns.current_jti_hash.unique is True
    assert inspect(IntegerBrowserSession).columns.expires_at.index is True
    assert inspect(IntegerBrowserSession).columns.revoked_at.index is True
    assert inspect(IntegerToken).columns.workspace_id.type.python_type is UUID
    assert inspect(IntegerWorkspace).columns.id.type.python_type is UUID
    assert (
        inspect(IntegerWorkspace).columns.personal_owner_user_id.type.python_type is int
    )
    assert inspect(IntegerMembership).columns.workspace_id.primary_key is True
    assert inspect(IntegerMembership).columns.user_id.primary_key is True
    assert [column.name for column in inspect(IntegerMembership).primary_key] == [
        "workspace_id",
        "user_id",
    ]
    assert inspect(IntegerMembership).columns.user_id.type.python_type is int
    assert inspect(IntegerWorkspaceOwned).columns.workspace_id.type.python_type is UUID
    assert inspect(IntegerWorkspaceOwned).columns.created_by_id.type.python_type is int
    assert inspect(IntegerWorkspaceOwned).columns.updated_by_id.type.python_type is int
    assert inspect(IntegerWorkspaceOwned).columns.deleted_by_id.type.python_type is int
    assert entity_id_parser_for_model(IntegerUser)("123") == 123


def test_uuid_mixins_use_uuid_columns_and_python_defaults() -> None:
    assert inspect(UUIDUser).columns.id.type.python_type is UUID
    assert inspect(UUIDInvite).columns.created_by_user_id.type.python_type is UUID
    assert inspect(UUIDInvite).columns.used_by_user_id.type.python_type is UUID
    assert inspect(UUIDToken).columns.user_id.type.python_type is UUID
    assert inspect(UUIDBrowserSession).columns.id.type.python_type is UUID
    assert inspect(UUIDBrowserSession).columns.user_id.type.python_type is UUID
    assert inspect(UUIDBrowserSession).columns.current_jti_hash.unique is True
    assert inspect(UUIDBrowserSession).columns.expires_at.index is True
    assert inspect(UUIDBrowserSession).columns.revoked_at.index is True
    assert inspect(UUIDToken).columns.workspace_id.type.python_type is UUID
    assert inspect(UUIDWorkspace).columns.id.type.python_type is UUID
    assert (
        inspect(UUIDWorkspace).columns.personal_owner_user_id.type.python_type is UUID
    )
    assert inspect(UUIDMembership).columns.workspace_id.primary_key is True
    assert inspect(UUIDMembership).columns.user_id.primary_key is True
    assert [column.name for column in inspect(UUIDMembership).primary_key] == [
        "workspace_id",
        "user_id",
    ]
    assert inspect(UUIDMembership).columns.user_id.type.python_type is UUID
    assert inspect(UUIDWorkspaceOwned).columns.workspace_id.type.python_type is UUID
    assert inspect(UUIDWorkspaceOwned).columns.created_by_id.type.python_type is UUID
    assert inspect(UUIDWorkspaceOwned).columns.updated_by_id.type.python_type is UUID
    assert inspect(UUIDWorkspaceOwned).columns.deleted_by_id.type.python_type is UUID

    engine = create_engine("sqlite+pysqlite:///:memory:")
    UUIDBase.metadata.create_all(engine)
    with Session(engine) as session:
        user = UUIDUser(username="casey", password_hash="hash")
        session.add(user)
        session.flush()
        workspace = UUIDWorkspace(
            name="Personal",
            kind="personal",
            personal_owner_user_id=user.id,
        )
        session.add(workspace)
        session.flush()
        session.add(
            UUIDMembership(workspace_id=workspace.id, user_id=user.id, role="owner")
        )
        record = UUIDTimestamped(name="record")
        session.add(record)
        workspace_record = UUIDWorkspaceOwned(
            workspace_id=workspace.id,
            created_by_id=user.id,
            updated_by_id=user.id,
            name="workspace record",
        )
        session.add(workspace_record)
        session.commit()

        assert isinstance(user.id, UUID) and user.id.version == 7
        assert isinstance(record.id, UUID) and record.id.version == 7
        assert isinstance(workspace.id, UUID) and workspace.id.version == 7
        assert (
            isinstance(workspace_record.id, UUID) and workspace_record.id.version == 7
        )
        assert workspace_record.workspace_id == workspace.id
        assert workspace_record.created_by_id == user.id
        assert workspace_record.updated_by_id == user.id
        assert workspace_record.deleted_by_id is None
        assert isinstance(record.created_at, datetime)
        assert isinstance(record.updated_at, datetime)
        assert record.deleted_at is None
        assert record.is_deleted is False


def test_model_specific_parser_rejects_wrong_identifier_kind() -> None:
    integer_parser = entity_id_parser_for_model(IntegerUser)
    uuid_parser = entity_id_parser_for_model(UUIDUser)
    value = UUIDUser().id

    # SQLAlchemy defaults are assigned at INSERT time, so use a persisted UUID.
    engine = create_engine("sqlite+pysqlite:///:memory:")
    UUIDBase.metadata.create_all(engine)
    with Session(engine) as session:
        user = UUIDUser(username="jordan", password_hash="hash")
        session.add(user)
        session.flush()
        value = user.id

    assert uuid_parser(str(value)) == value
    try:
        integer_parser(str(value))
    except ValueError:
        pass
    else:
        raise AssertionError("integer parser accepted a UUID")
