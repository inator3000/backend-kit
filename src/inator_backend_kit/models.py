"""SQLAlchemy declarative mixins for common Inator3000 models.

These are mixins rather than concrete mapped classes: every application keeps
control of its declarative ``Base``, table names and Alembic history.  Existing
integer auth mixins remain source-compatible while UUIDv7 variants are
available for new tables and gradual migrations.  Domain ownership is
workspace-first: workspaces always use UUIDv7 IDs, while users and actor audit
columns can remain integer based during an application's gradual migration.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, ClassVar, Optional
from uuid import UUID

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Uuid, func
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Mapped, MappedColumn, declared_attr, mapped_column
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.functions import FunctionElement

from ._auth_session_values import AUTH_PROVIDER_MAX_LENGTH, SIGN_IN_METHOD_MAX_LENGTH
from .ids import uuid7

SQLITE_NOW_SQL = "strftime('%Y-%m-%d %H:%M:%f000', 'now')"
"""The current time on SQLite in the text format SQLAlchemy binds a datetime.

SQLite's ``CURRENT_TIMESTAMP`` is ``2026-11-19 00:51:51``; SQLAlchemy binds
``2026-11-19 00:51:51.000000``. The two compare as unequal text, the short one
first, so a keyset cursor over a server-default timestamp never matched its
own second: pages repeated for ever (descending) or rows were dropped
(ascending) when several rows were created in one second.
"""


class timestamp_now(FunctionElement[datetime]):  # noqa: N801 - a SQL function
    """``now()`` as a server default or ``onupdate`` that keyset paging can compare.

    It is ``now()`` on PostgreSQL (the same DDL as ``func.now()``) and on
    SQLite the current time with microseconds in SQLAlchemy's storage format.
    """

    type = DateTime(timezone=True)
    inherit_cache = True
    name = "now"


@compiles(timestamp_now)
def _compile_timestamp_now(element: timestamp_now, compiler: SQLCompiler, **kw: Any) -> str:
    return compiler.process(func.now(), **kw)


@compiles(timestamp_now, "sqlite")
def _compile_timestamp_now_sqlite(
    element: timestamp_now, compiler: SQLCompiler, **kw: Any
) -> str:
    return f"({SQLITE_NOW_SQL})"


def integer_foreign_key(
    target: str,
    *,
    nullable: bool = False,
    ondelete: str | None = None,
    index: bool = False,
    unique: bool = False,
    primary_key: bool = False,
    sort_order: int = 0,
) -> MappedColumn[Any]:
    """Build an integer foreign-key column with consistent options."""
    return mapped_column(
        Integer,
        ForeignKey(target, ondelete=ondelete),
        nullable=nullable,
        index=index,
        unique=unique,
        primary_key=primary_key,
        sort_order=sort_order,
    )


def uuid7_foreign_key(
    target: str,
    *,
    nullable: bool = False,
    ondelete: str | None = None,
    index: bool = False,
    unique: bool = False,
    primary_key: bool = False,
    sort_order: int = 0,
) -> MappedColumn[Any]:
    """Build a UUID foreign-key column intended for UUIDv7 primary keys."""
    return mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(target, ondelete=ondelete),
        nullable=nullable,
        index=index,
        unique=unique,
        primary_key=primary_key,
        sort_order=sort_order,
    )


class IntegerPrimaryKeyMixin:
    """Backward-compatible autoincrementing integer primary key."""

    id: Mapped[int] = mapped_column(Integer, primary_key=True)


class UUIDv7PrimaryKeyMixin:
    """Application-generated UUIDv7 primary key.

    UUIDs are generated in Python so the mixin is database-portable and does
    not require a PostgreSQL extension or server-specific default.
    """

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid7,
    )


class CreatedAtMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=timestamp_now(),
    )


class UpdatedAtMixin:
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=timestamp_now(),
        onupdate=timestamp_now(),
    )


class SoftDeleteMixin:
    deleted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None


class WorkspaceMixin(UUIDv7PrimaryKeyMixin, CreatedAtMixin, UpdatedAtMixin):
    """Fields shared by all workspaces.

    Applications should normally inherit :class:`IntegerUserWorkspaceMixin`
    or :class:`UUIDv7UserWorkspaceMixin`, which also provide the unique
    ``personal_owner_user_id`` used to provision one personal workspace per
    user.  Shared workspaces leave that column ``NULL``.
    """

    name: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(32), default="personal")


class IntegerUserWorkspaceMixin(WorkspaceMixin):
    """UUIDv7 workspace whose personal owner has an integer user ID."""

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def personal_owner_user_id(cls) -> Mapped[Optional[int]]:
        return integer_foreign_key(
            f"{cls.__user_table__}.id",
            ondelete="CASCADE",
            nullable=True,
            unique=True,
        )


class UUIDv7UserWorkspaceMixin(WorkspaceMixin):
    """UUIDv7 workspace whose personal owner has a UUID user ID."""

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def personal_owner_user_id(cls) -> Mapped[Optional[UUID]]:
        return uuid7_foreign_key(
            f"{cls.__user_table__}.id",
            ondelete="CASCADE",
            nullable=True,
            unique=True,
        )


class _WorkspaceMembershipMixin:
    """Fields common to integer- and UUID-user memberships."""

    __workspace_table__: ClassVar[str] = "workspaces"

    @declared_attr
    def workspace_id(cls) -> Mapped[UUID]:
        return uuid7_foreign_key(
            f"{cls.__workspace_table__}.id",
            ondelete="CASCADE",
            primary_key=True,
            sort_order=-20,
        )

    role: Mapped[str] = mapped_column(String(16), default="viewer")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=timestamp_now(),
    )


class IntegerWorkspaceMembershipMixin(_WorkspaceMembershipMixin):
    """Many-to-many workspace membership for integer-ID users."""

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def user_id(cls) -> Mapped[int]:
        return integer_foreign_key(
            f"{cls.__user_table__}.id",
            ondelete="CASCADE",
            primary_key=True,
            sort_order=-10,
        )


class UUIDv7WorkspaceMembershipMixin(_WorkspaceMembershipMixin):
    """Many-to-many workspace membership for UUID-ID users."""

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def user_id(cls) -> Mapped[UUID]:
        return uuid7_foreign_key(
            f"{cls.__user_table__}.id",
            ondelete="CASCADE",
            primary_key=True,
            sort_order=-10,
        )


class WorkspaceOwnedMixin:
    """UUIDv7 workspace ownership for domain records."""

    __workspace_table__: ClassVar[str] = "workspaces"
    __workspace_ondelete__: ClassVar[str] = "CASCADE"

    @declared_attr
    def workspace_id(cls) -> Mapped[UUID]:
        return uuid7_foreign_key(
            f"{cls.__workspace_table__}.id",
            ondelete=cls.__workspace_ondelete__,
            index=True,
        )


class IntegerActorAuditMixin:
    """Creator and latest updater columns for integer-ID users.

    Actor FKs deliberately allow ``NULL`` and use ``SET NULL`` so migrations,
    system jobs, and future account deletion do not destroy domain history.
    Request-handling code should still stamp both values on every new row.
    """

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def created_by_id(cls) -> Mapped[Optional[int]]:
        return integer_foreign_key(
            f"{cls.__user_table__}.id",
            ondelete="SET NULL",
            nullable=True,
        )

    @declared_attr
    def updated_by_id(cls) -> Mapped[Optional[int]]:
        return integer_foreign_key(
            f"{cls.__user_table__}.id",
            ondelete="SET NULL",
            nullable=True,
        )


class UUIDv7ActorAuditMixin:
    """Creator and latest updater columns for UUID-ID users."""

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def created_by_id(cls) -> Mapped[Optional[UUID]]:
        return uuid7_foreign_key(
            f"{cls.__user_table__}.id",
            ondelete="SET NULL",
            nullable=True,
        )

    @declared_attr
    def updated_by_id(cls) -> Mapped[Optional[UUID]]:
        return uuid7_foreign_key(
            f"{cls.__user_table__}.id",
            ondelete="SET NULL",
            nullable=True,
        )


class IntegerDeletedByMixin:
    """Soft-delete actor column for integer-ID users."""

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def deleted_by_id(cls) -> Mapped[Optional[int]]:
        return integer_foreign_key(
            f"{cls.__user_table__}.id",
            ondelete="SET NULL",
            nullable=True,
        )


class UUIDv7DeletedByMixin:
    """Soft-delete actor column for UUID-ID users."""

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def deleted_by_id(cls) -> Mapped[Optional[UUID]]:
        return uuid7_foreign_key(
            f"{cls.__user_table__}.id",
            ondelete="SET NULL",
            nullable=True,
        )


class _AuthUserFieldsMixin:
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    email: Mapped[Optional[str]] = mapped_column(
        String(255), unique=True, nullable=True
    )
    password_hash: Mapped[str] = mapped_column(String(255))
    avatar_url: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    locale: Mapped[str] = mapped_column(String(16), default="en-US")
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)


class AuthUserMixin(IntegerPrimaryKeyMixin, CreatedAtMixin, _AuthUserFieldsMixin):
    """Existing integer-ID auth user schema."""


class UUIDv7AuthUserMixin(UUIDv7PrimaryKeyMixin, CreatedAtMixin, _AuthUserFieldsMixin):
    """Auth user schema for new UUIDv7 applications."""


class AdminUserFieldsMixin:
    """The columns the admin router needs on the user, next to an auth mixin.

    ``disabled_at`` set: the account cannot sign in, refresh or use a token.
    ``password_reset_hash`` is the SHA-256 of the one reset code an admin
    issued last, valid until ``password_reset_expires_at``; signing in with
    the reset clears both.
    """

    disabled_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    password_reset_hash: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, unique=True
    )
    password_reset_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class KitSettingMixin:
    """One instance-wide setting the kit keeps in the database, by key.

    Registration mode, who may create invites, the default invite lifetime,
    and the bootstrap claim (see ``kit_settings``). Environment variables
    stay for infrastructure and secrets.
    """

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=timestamp_now(), onupdate=timestamp_now()
    )


class _BrowserSessionFieldsMixin(
    UUIDv7PrimaryKeyMixin,
    CreatedAtMixin,
    UpdatedAtMixin,
):
    """Server-side state for one browser refresh-token family.

    Applications own the concrete mapped class and Alembic migration.  The
    current refresh JWT identifier is stored as a SHA-256 digest so a database
    read cannot recover a usable refresh credential.
    """

    current_jti_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        unique=True,
        index=True,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    revoked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )


class IntegerBrowserSessionMixin(_BrowserSessionFieldsMixin):
    """UUIDv7 browser-session family for an integer-ID user."""

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def user_id(cls) -> Mapped[int]:
        return integer_foreign_key(
            f"{cls.__user_table__}.id",
            ondelete="CASCADE",
            index=True,
        )


class UUIDv7BrowserSessionMixin(_BrowserSessionFieldsMixin):
    """UUIDv7 browser-session family for a UUIDv7-ID user."""

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def user_id(cls) -> Mapped[UUID]:
        return uuid7_foreign_key(
            f"{cls.__user_table__}.id",
            ondelete="CASCADE",
            index=True,
        )


class BrowserSessionClientMixin:
    """The browser a session was last used from, for the account's sessions list.

    Optional and additive: an application adds it next to its
    ``*BrowserSessionMixin`` together with a migration that adds the two
    nullable columns. The kit then records the User-Agent and the client
    address at sign-in and again at every refresh; without it the sessions
    list still shows when each session started and was last active, with no
    device or address. Sessions from before the columns existed show none
    until their next refresh.
    """

    user_agent: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)


class BrowserSessionSignInMixin:
    """How a session signed in, for the account's sessions list.

    Optional and additive, like ``BrowserSessionClientMixin``: an application
    adds it next to its ``*BrowserSessionMixin`` together with a migration
    that adds the two nullable columns. The kit records the method when it
    starts a session (``password`` for a password sign-in or registration,
    ``sso`` for single sign-on) and, for single sign-on, the provider's name
    as its login button shows it (``OIDC_BUTTON_LABEL``, e.g. "Authentik").
    A refresh keeps both. Sessions from before the columns existed have
    neither.
    """

    auth_method: Mapped[Optional[str]] = mapped_column(
        String(SIGN_IN_METHOD_MAX_LENGTH), nullable=True
    )
    auth_provider: Mapped[Optional[str]] = mapped_column(
        String(AUTH_PROVIDER_MAX_LENGTH), nullable=True
    )


class _InviteCodeFieldsMixin:
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    note: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    used_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class InviteCodeHintMixin:
    """Store invite codes as hashes, next to an invite mixin.

    With this column ``code`` holds the SHA-256 of the code and
    ``code_hint`` its last four characters (see ``invite_codes``).
    """

    code_hint: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)


class InviteCodeMixin(IntegerPrimaryKeyMixin, CreatedAtMixin, _InviteCodeFieldsMixin):
    """Existing invite schema referencing integer user IDs."""

    @declared_attr
    def created_by_user_id(cls) -> Mapped[Optional[int]]:
        return integer_foreign_key("users.id", ondelete="SET NULL", nullable=True)

    @declared_attr
    def used_by_user_id(cls) -> Mapped[Optional[int]]:
        return integer_foreign_key("users.id", ondelete="SET NULL", nullable=True)


class UUIDv7InviteCodeMixin(
    UUIDv7PrimaryKeyMixin, CreatedAtMixin, _InviteCodeFieldsMixin
):
    """Invite schema referencing UUID user IDs."""

    @declared_attr
    def created_by_user_id(cls) -> Mapped[Optional[UUID]]:
        return uuid7_foreign_key("users.id", ondelete="SET NULL", nullable=True)

    @declared_attr
    def used_by_user_id(cls) -> Mapped[Optional[UUID]]:
        return uuid7_foreign_key("users.id", ondelete="SET NULL", nullable=True)


class _ApiTokenFieldsMixin:
    name: Mapped[str] = mapped_column(String(128))
    prefix: Mapped[str] = mapped_column(String(8))
    last4: Mapped[str] = mapped_column(String(8))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ApiTokenScopesMixin:
    """Opt-in column holding what an API token may reach.

    Space-separated scope names, as ``TokensConfig.scopes`` offers them.
    ``NULL`` (every token minted before the column existed) means ``all``,
    so adding the column narrows no existing token.
    """

    scopes: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)


class _WorkspaceScopedApiTokenMixin:
    __workspace_table__: ClassVar[str] = "workspaces"

    @declared_attr
    def workspace_id(cls) -> Mapped[UUID]:
        return uuid7_foreign_key(
            f"{cls.__workspace_table__}.id",
            ondelete="CASCADE",
            index=True,
        )


class ApiTokenMixin(
    IntegerPrimaryKeyMixin,
    CreatedAtMixin,
    _ApiTokenFieldsMixin,
    _WorkspaceScopedApiTokenMixin,
):
    """Workspace-scoped API token referencing an integer-ID user."""

    @declared_attr
    def user_id(cls) -> Mapped[int]:
        return integer_foreign_key("users.id", ondelete="CASCADE", index=True)


class UUIDv7ApiTokenMixin(
    UUIDv7PrimaryKeyMixin,
    CreatedAtMixin,
    _ApiTokenFieldsMixin,
    _WorkspaceScopedApiTokenMixin,
):
    """Workspace-scoped API token referencing a UUID-ID user."""

    @declared_attr
    def user_id(cls) -> Mapped[UUID]:
        return uuid7_foreign_key("users.id", ondelete="CASCADE", index=True)
