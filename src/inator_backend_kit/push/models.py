"""Reference persistence for push subscriptions: model mixins and a store.

The application owns the mapped class and its Alembic migration, as with the
kit's other mixins::

    class PushSubscription(Base, IntegerPushSubscriptionMixin):
        __tablename__ = "push_subscriptions"

    store = SqlAlchemyPushSubscriptionStore(async_session, PushSubscription)

The endpoint is unique through its SHA-256 (``endpoint_sha256``): endpoints
run to several hundred characters, too long to index comfortably.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, ClassVar
from uuid import UUID

from sqlalchemy import DateTime, String, Text, delete, select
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
from .subscriptions import PushSubscriptionInfo

DEFAULT_MAX_SUBSCRIPTIONS_PER_USER = 10


def endpoint_digest(endpoint: str) -> str:
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()


class _PushSubscriptionFieldsMixin(UUIDv7PrimaryKeyMixin, CreatedAtMixin):
    endpoint: Mapped[str] = mapped_column(Text, nullable=False)
    endpoint_sha256: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    p256dh: Mapped[str] = mapped_column(String(128), nullable=False)
    auth: Mapped[str] = mapped_column(String(64), nullable=False)
    # Set by every save; the oldest subscriptions beyond the cap go first.
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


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


class SqlAlchemyPushSubscriptionStore[UserIdT]:
    """:class:`~inator_backend_kit.push.PushSubscriptionStore` on one table.

    ``sessions`` makes an ``AsyncSession`` (an ``async_sessionmaker``); each
    method runs and commits its own transaction. A user keeps at most
    ``max_per_user`` subscriptions; saving one more forgets the least recently
    saved.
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
        try:
            await self._save(user_id, subscription)
        except IntegrityError as error:
            # Two requests inserted the same new endpoint at once; the second
            # now finds the first's row and updates it.
            if not is_unique_violation(error):
                raise
            await self._save(user_id, subscription)

    async def _save(self, user_id: UserIdT, subscription: PushSubscriptionInfo) -> None:
        model = self._model
        digest = endpoint_digest(subscription.endpoint)
        async with self._sessions() as session, session.begin():
            row = (
                await session.execute(
                    select(model).where(model.endpoint_sha256 == digest).with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                row = model(endpoint_sha256=digest)
                session.add(row)
            row.user_id = user_id
            row.endpoint = subscription.endpoint
            row.p256dh = subscription.p256dh
            row.auth = subscription.auth
            row.saved_at = datetime.now(UTC)
            await session.flush()
            surplus = (
                select(model.id)
                .where(model.user_id == user_id)
                .order_by(model.saved_at.desc(), model.id.desc())
                .offset(self._max_per_user)
            )
            stale = list((await session.execute(surplus)).scalars())
            if stale:
                await session.execute(delete(model).where(model.id.in_(stale)))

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
                    .where(model.user_id == user_id)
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


__all__ = [
    "DEFAULT_MAX_SUBSCRIPTIONS_PER_USER",
    "IntegerPushSubscriptionMixin",
    "SqlAlchemyPushSubscriptionStore",
    "UUIDv7PushSubscriptionMixin",
    "endpoint_digest",
]
