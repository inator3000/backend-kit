from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from inator_backend_kit import (
    ApiTokenMixin,
    AuthUserMixin,
    CreatedAtMixin,
    IntegerPrimaryKeyMixin,
    InviteCodeMixin,
    SoftDeleteMixin,
    UUIDv7ApiTokenMixin,
    UUIDv7AuthUserMixin,
    UUIDv7InviteCodeMixin,
    UUIDv7PrimaryKeyMixin,
    UUIDv7UserOwnedMixin,
    UpdatedAtMixin,
    UserOwnedMixin,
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


class IntegerOwned(IntegerPrimaryKeyMixin, UserOwnedMixin, IntegerBase):
    __tablename__ = "owned_records"
    name: Mapped[str] = mapped_column()


class UUIDBase(DeclarativeBase):
    pass


class UUIDUser(UUIDv7AuthUserMixin, UUIDBase):
    __tablename__ = "users"


class UUIDInvite(UUIDv7InviteCodeMixin, UUIDBase):
    __tablename__ = "invite_codes"


class UUIDToken(UUIDv7ApiTokenMixin, UUIDBase):
    __tablename__ = "api_tokens"


class UUIDOwned(
    UUIDv7PrimaryKeyMixin,
    UUIDv7UserOwnedMixin,
    CreatedAtMixin,
    UpdatedAtMixin,
    SoftDeleteMixin,
    UUIDBase,
):
    __tablename__ = "owned_records"
    name: Mapped[str] = mapped_column()


def test_integer_auth_mixins_keep_integer_columns() -> None:
    assert inspect(IntegerUser).columns.id.type.python_type is int
    assert inspect(IntegerInvite).columns.created_by_user_id.type.python_type is int
    assert inspect(IntegerInvite).columns.used_by_user_id.type.python_type is int
    assert inspect(IntegerToken).columns.user_id.type.python_type is int
    assert inspect(IntegerOwned).columns.user_id.type.python_type is int
    assert entity_id_parser_for_model(IntegerUser)("123") == 123


def test_uuid_mixins_use_uuid_columns_and_python_defaults() -> None:
    assert inspect(UUIDUser).columns.id.type.python_type is UUID
    assert inspect(UUIDInvite).columns.created_by_user_id.type.python_type is UUID
    assert inspect(UUIDInvite).columns.used_by_user_id.type.python_type is UUID
    assert inspect(UUIDToken).columns.user_id.type.python_type is UUID
    assert inspect(UUIDOwned).columns.user_id.type.python_type is UUID

    engine = create_engine("sqlite+pysqlite:///:memory:")
    UUIDBase.metadata.create_all(engine)
    with Session(engine) as session:
        user = UUIDUser(username="asuka", password_hash="hash")
        session.add(user)
        session.flush()
        record = UUIDOwned(user_id=user.id, name="record")
        session.add(record)
        session.commit()

        assert isinstance(user.id, UUID) and user.id.version == 7
        assert isinstance(record.id, UUID) and record.id.version == 7
        assert record.user_id == user.id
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
        user = UUIDUser(username="misaka", password_hash="hash")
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
