"""Reference persistence for push subscriptions: model mixins and a store.

The application owns the mapped class and its Alembic migration, as with the
kit's other mixins::

    class PushSubscription(Base, IntegerPushSubscriptionMixin):
        __tablename__ = "push_subscriptions"

    store = SqlAlchemyPushSubscriptionStore(async_session, PushSubscription)

The endpoint is unique through its SHA-256 (``endpoint_sha256``): endpoints
run to several hundred characters, too long to index comfortably.

Each row is also a device in the user's list (2.9.0): ``name``,
``last_sent_at`` and ``removed_at``, all nullable. A device removed from
another device keeps its row with ``removed_at`` set, the endpoint and keys
blanked, until its page next re-sends the subscription (refused once) or the
user turns notifications on there again.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, ClassVar
from uuid import UUID

from sqlalchemy import DateTime, String, Text, delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from ..database_errors import is_unique_violation
from ..models import (
    CreatedAtMixin,
    UUIDv7PrimaryKeyMixin,
    integer_foreign_key,
    uuid7_foreign_key,
)
from .subscriptions import (
    MAX_DEVICE_NAME_LENGTH,
    PushDevice,
    PushSubscriptionInfo,
    endpoint_digest,
)

DEFAULT_MAX_SUBSCRIPTIONS_PER_USER = 10


class _PushSubscriptionFieldsMixin(UUIDv7PrimaryKeyMixin, CreatedAtMixin):
    endpoint: Mapped[str] = mapped_column(Text, nullable=False)
    endpoint_sha256: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    p256dh: Mapped[str] = mapped_column(String(128), nullable=False)
    auth: Mapped[str] = mapped_column(String(64), nullable=False)
    # Set by every save; the oldest subscriptions beyond the cap go first.
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The device's name in the user's list; NULL until a browser gives one.
    name: Mapped[str | None] = mapped_column(String(MAX_DEVICE_NAME_LENGTH), nullable=True)
    # When the push service last took a notification for it.
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Removed from the device list: sent nothing, not listed, endpoint and keys blanked.
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class IntegerPushSubscriptionMixin(_PushSubscriptionFieldsMixin):
    """A push subscription of an integer-ID user."""

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def user_id(cls) -> Mapped[int]:
        return integer_foreign_key(f"{cls.__user_table__}.id", ondelete="CASCADE", index=True)


class UUIDv7PushSubscriptionMixin(_PushSubscriptionFieldsMixin):
    """A push subscription of a UUIDv7-ID user."""

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def user_id(cls) -> Mapped[UUID]:
        return uuid7_foreign_key(f"{cls.__user_table__}.id", ondelete="CASCADE", index=True)


def _aware(moment: datetime | None) -> datetime | None:
    # SQLite hands back naive datetimes; the column is UTC either way.
    if moment is None or moment.tzinfo is not None:
        return moment
    return moment.replace(tzinfo=UTC)


class SqlAlchemyPushSubscriptionStore[UserIdT]:
    """:class:`~inator_backend_kit.push.PushDeviceStore` on one table.

    ``sessions`` makes an ``AsyncSession`` (an ``async_sessionmaker``); each
    method runs and commits its own transaction. A user keeps at most
    ``max_per_user`` subscriptions; saving one more forgets the least recently
    saved. Removed devices count apart, under the same cap.
    """

    def __init__(
        self,
        sessions: Callable[[], AsyncSession],
        model: type[Any],
        *,
        max_per_user: int = DEFAULT_MAX_SUBSCRIPTIONS_PER_USER,
    ) -> None:
        if max_per_user < 1:
            raise ValueError("max_per_user must be at least 1")
        self._sessions = sessions
        self._model = model
        self._max_per_user = max_per_user

    async def save(self, user_id: UserIdT, subscription: PushSubscriptionInfo) -> None:
        await self.save_device(user_id, subscription, name=None, resume=False)

    async def save_device(
        self,
        user_id: UserIdT,
        subscription: PushSubscriptionInfo,
        *,
        name: str | None,
        resume: bool,
    ) -> bool:
        try:
            return await self._save(user_id, subscription, name, resume)
        except IntegrityError as error:
            # Two requests inserted the same new endpoint at once; the second
            # now finds the first's row and updates it.
            if not is_unique_violation(error):
                raise
            return await self._save(user_id, subscription, name, resume)

    async def _save(
        self, user_id: UserIdT, subscription: PushSubscriptionInfo, name: str | None, resume: bool
    ) -> bool:
        model = self._model
        digest = endpoint_digest(subscription.endpoint)
        now = datetime.now(UTC)
        async with self._sessions() as session, session.begin():
            row = (
                await session.execute(
                    select(model).where(model.endpoint_sha256 == digest).with_for_update()
                )
            ).scalar_one_or_none()
            if row is not None and row.removed_at is not None and resume:
                # Removed from another device: the page re-sending what it
                # holds does not undo that. Asked once; the page drops it.
                await session.delete(row)
                return False
            if row is None:
                row = model(endpoint_sha256=digest, created_at=now)
                session.add(row)
            elif row.user_id != user_id or row.removed_at is not None:
                # Another account's device, or one removed and now turned on
                # again: a new device in this list.
                row.created_at = now
                row.name = None
                row.last_sent_at = None
                row.removed_at = None
            row.user_id = user_id
            row.endpoint = subscription.endpoint
            row.p256dh = subscription.p256dh
            row.auth = subscription.auth
            row.saved_at = now
            if row.name is None:
                row.name = name
            await session.flush()
            for removed in (False, True):
                surplus = (
                    select(model.id)
                    .where(
                        model.user_id == user_id,
                        model.removed_at.is_not(None) if removed else model.removed_at.is_(None),
                    )
                    .order_by(model.saved_at.desc(), model.id.desc())
                    .offset(self._max_per_user)
                )
                stale = list((await session.execute(surplus)).scalars())
                if stale:
                    await session.execute(delete(model).where(model.id.in_(stale)))
            return True

    async def remove(self, user_id: UserIdT, endpoint: str) -> bool:
        model = self._model
        async with self._sessions() as session, session.begin():
            result = await session.execute(
                delete(model).where(
                    model.endpoint_sha256 == endpoint_digest(endpoint),
                    model.user_id == user_id,
                )
            )
            return bool(result.rowcount)

    async def for_user(self, user_id: UserIdT) -> Sequence[PushSubscriptionInfo]:
        model = self._model
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(model.endpoint, model.p256dh, model.auth)
                    .where(model.user_id == user_id, model.removed_at.is_(None))
                    .order_by(model.saved_at.desc())
                )
            ).all()
        return [PushSubscriptionInfo(endpoint, p256dh, auth) for endpoint, p256dh, auth in rows]

    async def prune(self, endpoint: str) -> None:
        model = self._model
        async with self._sessions() as session, session.begin():
            await session.execute(
                delete(model).where(model.endpoint_sha256 == endpoint_digest(endpoint))
            )

    def _device(self, row: Any) -> PushDevice:
        return PushDevice(
            id=row.id,
            name=row.name,
            created_at=_aware(row.created_at),  # type: ignore[arg-type]
            last_sent_at=_aware(row.last_sent_at),
            endpoint=row.endpoint,
        )

    def _own(self, user_id: UserIdT, device_id: UUID) -> Any:
        model = self._model
        return select(model).where(
            model.id == device_id, model.user_id == user_id, model.removed_at.is_(None)
        )

    async def devices(self, user_id: UserIdT) -> Sequence[PushDevice]:
        model = self._model
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(model)
                    .where(model.user_id == user_id, model.removed_at.is_(None))
                    .order_by(model.created_at.desc(), model.id.desc())
                )
            ).scalars()
            return [self._device(row) for row in rows]

    async def rename_device(self, user_id: UserIdT, device_id: UUID, name: str) -> PushDevice | None:
        async with self._sessions() as session, session.begin():
            row = (
                await session.execute(self._own(user_id, device_id).with_for_update())
            ).scalar_one_or_none()
            if row is None:
                return None
            row.name = name
            await session.flush()
            return self._device(row)

    async def remove_device(self, user_id: UserIdT, device_id: UUID) -> bool:
        async with self._sessions() as session, session.begin():
            row = (
                await session.execute(self._own(user_id, device_id).with_for_update())
            ).scalar_one_or_none()
            if row is None:
                return False
            # Only the digest stays, to refuse the page's next resume.
            row.removed_at = datetime.now(UTC)
            row.endpoint = ""
            row.p256dh = ""
            row.auth = ""
            row.name = None
            row.last_sent_at = None
            return True

    async def mark_sent(self, endpoints: Sequence[str], at: datetime) -> None:
        if not endpoints:
            return
        model = self._model
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(model)
                .where(model.endpoint_sha256.in_([endpoint_digest(item) for item in endpoints]))
                .values(last_sent_at=at)
            )


__all__ = [
    "DEFAULT_MAX_SUBSCRIPTIONS_PER_USER",
    "IntegerPushSubscriptionMixin",
    "SqlAlchemyPushSubscriptionStore",
    "UUIDv7PushSubscriptionMixin",
    "endpoint_digest",
]
