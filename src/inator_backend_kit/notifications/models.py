"""Model mixins of the four notification tables. The application owns the
mapped classes and their Alembic migration, as with ``push_subscriptions``::

    class Notification(NotificationMixin, Base):
        __tablename__ = "notifications"

    class NotificationDelivery(NotificationDeliveryMixin, Base):
        __tablename__ = "notification_deliveries"

    class NotificationPreference(NotificationPreferenceMixin, Base):
        __tablename__ = "notification_preferences"

    class NotificationSettings(NotificationSettingsMixin, Base):
        __tablename__ = "notification_settings"

``NotificationSettings`` also holds the user's ntfy topic URL and access
token. The token column is plain text unless the class names its type, as
``EncryptedText`` for an application with a keyring (the ``secrets`` extra)::

    class NotificationSettings(NotificationSettingsMixin, Base):
        __tablename__ = "notification_settings"
        __ntfy_token_type__ = EncryptedText("notifications.ntfy_token", keyring=KeyringFile.load)

No route answers the token either way.

``__user_table__`` (default ``users``) and ``__user_id_type__`` (``"uuid"``
or ``"integer"``) say whose rows they are; ``__workspace_table__`` (default
``workspaces``; ``None`` for an application without workspaces) where a
notification's link belongs.
"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any, ClassVar, Literal
from uuid import UUID

from sqlalchemy import (
    Boolean,
    Text,
    CheckConstraint,
    Date,
    DateTime,
    Index,
    Integer,
    String,
    Time,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, declared_attr, mapped_column
from sqlalchemy.types import TypeEngine

from ..models import (
    CreatedAtMixin,
    UUIDv7PrimaryKeyMixin,
    integer_foreign_key,
    timestamp_now,
    uuid7_foreign_key,
)
from .events import DELIVERED_CHANNELS, MAX_EVENT_KEY_LENGTH, Channel
from .ntfy import MAX_NTFY_URL_LENGTH

MAX_TITLE_LENGTH = 200
MAX_BODY_LENGTH = 1000
MAX_URL_LENGTH = 2048
MAX_DEDUPE_KEY_LENGTH = 200
MAX_TAG_LENGTH = 64
MAX_ERROR_LENGTH = 2000
DEFAULT_TIME_ZONE = "Europe/Kyiv"
# The time of the day's notices until an account picks one.
DEFAULT_SEND_AT = time(9, 0)

DELIVERY_STATUSES = ("pending", "sent", "skipped", "failed")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


def _user_fk(cls: Any, **options: Any) -> Any:
    target = f"{cls.__user_table__}.id"
    if cls.__user_id_type__ == "integer":
        return integer_foreign_key(target, ondelete="CASCADE", **options)
    return uuid7_foreign_key(target, ondelete="CASCADE", **options)


class _UserOwned:
    __user_table__: ClassVar[str] = "users"
    __user_id_type__: ClassVar[Literal["uuid", "integer"]] = "uuid"


class NotificationMixin(_UserOwned, UUIDv7PrimaryKeyMixin, CreatedAtMixin):
    """One notification in a user's inbox.

    ``dedupe_key`` is unique per user: telling a user the same thing twice
    stores it once. ``tag`` groups notifications that replace one another on
    a device (the Web Push tag). ``read_at`` NULL is unread.
    ``withdrawn_at`` is when :meth:`~.service.Notifier.withdraw` took it
    back (it became wrong: an alarm that cleared); NULL while it stands.
    """

    __workspace_table__: ClassVar[str | None] = "workspaces"

    @declared_attr
    def user_id(cls) -> Mapped[Any]:
        return _user_fk(cls)

    @declared_attr
    def workspace_id(cls) -> Mapped[UUID | None]:
        if cls.__workspace_table__ is None:
            return mapped_column(Uuid(as_uuid=True), nullable=True)
        return uuid7_foreign_key(
            f"{cls.__workspace_table__}.id", nullable=True, ondelete="CASCADE", index=True
        )

    event: Mapped[str] = mapped_column(String(MAX_EVENT_KEY_LENGTH), nullable=False)
    title: Mapped[str] = mapped_column(String(MAX_TITLE_LENGTH), nullable=False)
    body: Mapped[str] = mapped_column(
        String(MAX_BODY_LENGTH), nullable=False, default="", server_default=""
    )
    url: Mapped[str | None] = mapped_column(String(MAX_URL_LENGTH), nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(MAX_DEDUPE_KEY_LENGTH), nullable=False)
    tag: Mapped[str | None] = mapped_column(String(MAX_TAG_LENGTH), nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @declared_attr.directive
    def __table_args__(cls) -> tuple[Any, ...]:
        name = cls.__tablename__
        return (
            UniqueConstraint("user_id", "dedupe_key", name=f"uq_{name}_user_dedupe"),
            Index(f"ix_{name}_user_created", "user_id", text("created_at DESC"), text("id DESC")),
            Index(
                f"ix_{name}_user_unread",
                "user_id",
                postgresql_where=text("read_at IS NULL"),
                sqlite_where=text("read_at IS NULL"),
            ),
        )


class NotificationDeliveryMixin(UUIDv7PrimaryKeyMixin, CreatedAtMixin):
    """One notification on its way to one channel other than the inbox: an
    outbox row under :class:`~inator_backend_kit.leases.LeaseQueue`'s
    default columns. ``available_at`` NULL closes it."""

    __notification_table__: ClassVar[str] = "notifications"

    @declared_attr
    def notification_id(cls) -> Mapped[UUID]:
        return uuid7_foreign_key(f"{cls.__notification_table__}.id", ondelete="CASCADE")

    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_token: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_error: Mapped[str | None] = mapped_column(String(MAX_ERROR_LENGTH), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @declared_attr.directive
    def __table_args__(cls) -> tuple[Any, ...]:
        name = cls.__tablename__
        channels = tuple(channel.value for channel in DELIVERED_CHANNELS)
        return (
            UniqueConstraint("notification_id", "channel", name=f"uq_{name}_notification_channel"),
            CheckConstraint(_in("channel", channels), name=f"ck_{name}_channel"),
            CheckConstraint(_in("status", DELIVERY_STATUSES), name=f"ck_{name}_status"),
            Index(
                f"ix_{name}_due",
                "available_at",
                postgresql_where=text("available_at IS NOT NULL"),
                sqlite_where=text("available_at IS NOT NULL"),
            ),
        )


class NotificationPreferenceMixin(_UserOwned):
    """A user's choice for one event on one channel. No row: the event's
    default."""

    @declared_attr
    def user_id(cls) -> Mapped[Any]:
        # First in the key, so one user's choices are one range of it.
        return _user_fk(cls, primary_key=True, sort_order=-1)

    event: Mapped[str] = mapped_column(String(MAX_EVENT_KEY_LENGTH), primary_key=True)
    channel: Mapped[str] = mapped_column(String(16), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=timestamp_now()
    )

    @declared_attr.directive
    def __table_args__(cls) -> tuple[Any, ...]:
        channels = tuple(channel.value for channel in Channel)
        return (CheckConstraint(_in("channel", channels), name=f"ck_{cls.__tablename__}_channel"),)


class NotificationSettingsMixin(_UserOwned):
    """A user's quiet hours on their own zone's clock; both ends or neither.
    A window may wrap midnight (22:00–07:00). Their ntfy topic URL (none: no
    ntfy for them) and its access token, never without the URL."""

    __ntfy_token_type__: ClassVar[TypeEngine[Any] | None] = None

    @declared_attr
    def user_id(cls) -> Mapped[Any]:
        return _user_fk(cls, primary_key=True)

    quiet_from: Mapped[time | None] = mapped_column(Time, nullable=True)
    quiet_to: Mapped[time | None] = mapped_column(Time, nullable=True)
    time_zone: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_TIME_ZONE, server_default=DEFAULT_TIME_ZONE
    )
    ntfy_url: Mapped[str | None] = mapped_column(String(MAX_NTFY_URL_LENGTH), nullable=True)

    @declared_attr
    def ntfy_token(cls) -> Mapped[str | None]:
        return mapped_column(cls.__ntfy_token_type__ or Text(), nullable=True)

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=timestamp_now()
    )

    @declared_attr.directive
    def __table_args__(cls) -> tuple[Any, ...]:
        return (
            CheckConstraint(
                "(quiet_from IS NULL) = (quiet_to IS NULL)",
                name=f"ck_{cls.__tablename__}_quiet_pair",
            ),
            CheckConstraint(
                "ntfy_token IS NULL OR ntfy_url IS NOT NULL",
                name=f"ck_{cls.__tablename__}_ntfy_token_url",
            ),
        )


class DailyNoticeSettingsMixin(_UserOwned):
    """The time of an account's daily notices, on its Preferences zone's
    clock (:mod:`.daily`). One row per account, for every workspace it is a
    member of; no row until it picks a time: :data:`DEFAULT_SEND_AT`.

    The columns are Thinginator's ``maintenance_digest_settings``
    (``user_id``, ``send_at``), so a table of that shape maps onto it as it
    is; an application may add columns of its own.
    """

    @declared_attr
    def user_id(cls) -> Mapped[Any]:
        return _user_fk(cls, primary_key=True)

    # No server default: a row is written with every field (a schema check
    # cannot compare a time default).
    send_at: Mapped[time] = mapped_column(Time, nullable=False, default=DEFAULT_SEND_AT)


class DailyNoticeStateMixin(_UserOwned):
    """The day an account was last told a workspace's daily notices: taken
    in the transaction that stores them, so a restart or a second replica
    never tells a day twice and a failure stores neither.

    The columns are Thinginator's ``maintenance_notice_state``
    (``user_id``, ``workspace_id``, ``last_sent_on``).
    ``__workspace_table__`` (default ``workspaces``) is where the workspace
    lives.
    """

    __workspace_table__: ClassVar[str] = "workspaces"

    @declared_attr
    def user_id(cls) -> Mapped[Any]:
        return _user_fk(cls, primary_key=True)

    @declared_attr
    def workspace_id(cls) -> Mapped[UUID]:
        return uuid7_foreign_key(
            f"{cls.__workspace_table__}.id", ondelete="CASCADE", primary_key=True
        )

    last_sent_on: Mapped[date] = mapped_column(Date, nullable=False)


__all__ = [
    "DEFAULT_SEND_AT",
    "DEFAULT_TIME_ZONE",
    "DailyNoticeSettingsMixin",
    "DailyNoticeStateMixin",
    "DELIVERY_STATUSES",
    "MAX_BODY_LENGTH",
    "MAX_DEDUPE_KEY_LENGTH",
    "MAX_TAG_LENGTH",
    "MAX_TITLE_LENGTH",
    "MAX_URL_LENGTH",
    "NotificationDeliveryMixin",
    "NotificationMixin",
    "NotificationPreferenceMixin",
    "NotificationSettingsMixin",
]
