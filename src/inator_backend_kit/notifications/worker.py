"""The outbox worker: takes due delivery rows under a lease, sends each one
through its channel and closes, retries or skips it.

Run :meth:`DeliveryWorker.run_once` from a
:class:`~inator_backend_kit.background_workers.PeriodicJob`. Rows are claimed
``FOR UPDATE SKIP LOCKED`` (PostgreSQL), so a second replica never sends the
same row; a worker that dies mid-send leaves a lease that expires and the
row is claimed again.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ..datetimes import as_utc, iana_timezone
from ..leases import Lease, LeaseQueue, exponential_backoff
from .events import Channel
from .ntfy import NtfyTarget
from .quiet import quiet_until
from .service import Notifier

LOGGER = logging.getLogger(__name__)

LEASE_SECONDS = 60.0
MAX_ATTEMPTS = 8
BATCH = 50
STALE_AFTER = timedelta(hours=24)
"""A push not out a day after it was raised is skipped: "due today" a day late is noise."""


class PushReportLike(Protocol):
    @property
    def delivered(self) -> int: ...

    @property
    def failed(self) -> int: ...


class PushSending(Protocol):
    """:class:`~inator_backend_kit.push.PushSender`'s ``send`` and ``withdraw``,
    as the worker uses them."""

    def send(self, user_id: Any, title: str, body: str = "", **options: Any) -> Awaitable[PushReportLike]: ...

    def withdraw(self, user_id: Any, tag: str) -> Awaitable[PushReportLike]: ...


class NtfyResultLike(Protocol):
    @property
    def status(self) -> str: ...

    @property
    def error(self) -> str | None: ...


class NtfySending(Protocol):
    """:class:`~inator_backend_kit.notifications.NtfySender`'s ``send``."""

    def send(
        self, target: NtfyTarget, title: str, body: str = "", *, url: str | None = None
    ) -> Awaitable[NtfyResultLike]: ...


def _failed(now: datetime) -> dict[str, Any]:
    """What closes a row whose attempts are spent, however they were spent."""

    return {"status": "failed", "finished_at": now}


@dataclass(frozen=True)
class Outcome:
    status: str  # sent, skipped, failed, or "retry"
    error: str | None = None


@dataclass
class DeliveryWorker:
    """Delivers one application's queued notifications.

    ``sessions`` makes an ``AsyncSession`` (an ``async_sessionmaker``);
    ``push`` is the application's push sender, ``None`` when it has no VAPID
    keys, and ``ntfy`` its :class:`NtfySender`, ``None`` for an application
    without ntfy (rows queued for a channel the server lacks are skipped).
    Each ntfy row goes to its user's topic URL as it is when it is sent.

    A withdrawn notification's rows not sent yet are skipped (``withdrawn``);
    its push row that was sent comes back (:meth:`Notifier.withdraw`) and
    goes out as a withdraw, at once, whatever the quiet hours, the age or the
    user's choices, unless a newer notification with the same tag stands for
    that user and its push was shown (it already replaced this one on the
    devices); a newer push shown while the withdraw was on its way is shown
    again after it. The row stays ``sent``; a withdraw no service took is retried
    like a send and, its attempts spent, closed still ``sent`` with the error.
    """

    notifier: Notifier
    sessions: Callable[[], AsyncSession]
    push: PushSending | None = None
    ntfy: NtfySending | None = None
    batch: int = BATCH
    max_attempts: int = MAX_ATTEMPTS
    backoff: Callable[[int], float] = exponential_backoff(30.0, 3600.0)

    def __post_init__(self) -> None:
        self.queue = LeaseQueue(
            self.notifier.tables.delivery,
            lease_seconds=LEASE_SECONDS,
            max_attempts=self.max_attempts,
            backoff=self.backoff,
            exhausted_values=_failed,
        )

    async def run_once(self, now: datetime | None = None) -> int:
        """Send what is due; returns how many rows it finished (sent or skipped)."""

        now = now or datetime.now(UTC)
        async with self.sessions() as session, session.begin():
            leases = await self.queue.claim(session, limit=self.batch, now=now)
        finished = 0
        for lease in leases:
            try:
                finished += await self._deliver(lease, now)
            except Exception:
                LOGGER.exception("A notification delivery failed unexpectedly")
                exhausted = (lease.attempts or 0) >= self.max_attempts
                async with self.sessions() as session, session.begin():
                    await self.queue.fail(
                        session,
                        lease,
                        error="unexpected error",
                        values=_failed(now) if exhausted else None,
                        now=now,
                    )
        return finished

    async def _deliver(self, lease: Lease, now: datetime) -> int:
        tables = self.notifier.tables
        n, s = tables.notification, tables.settings
        row = lease.row
        async with self.sessions() as session:
            notification = (
                await session.execute(sa.select(n).where(n.id == row.notification_id))
            ).scalar_one_or_none()
            settings = (
                await session.get(s, notification.user_id) if notification is not None else None
            )
            # On the zone the window is held by (``Notifier.quiet_hours``).
            quiet = (
                await self.notifier.quiet_hours(session, notification.user_id)
                if notification is not None
                else None
            )
            wanted = (
                await self.notifier.channels_for(session, notification.user_id, notification.event)
                if notification is not None and notification.event in self.notifier.events
                else set()
            )
        if notification is None:
            return await self._close(lease, now, Outcome("skipped", "notification gone"))
        if notification.withdrawn_at is not None:
            if row.channel == Channel.PUSH.value and row.status == "sent":
                return await self._withdraw(lease, now, notification)
            return await self._close(lease, now, Outcome("skipped", "withdrawn"))
        if settings is not None and quiet is not None:
            ends = quiet_until(now, iana_timezone(quiet.time_zone), quiet.quiet_from, quiet.quiet_to)
            if ends is not None:
                # Quiet hours set after the row was queued: wait, without spending an attempt.
                async with self.sessions() as session, session.begin():
                    await self.queue.fail(
                        session,
                        lease,
                        error="quiet hours",
                        retry_after=(ends - now).total_seconds(),
                        count_attempt=False,
                        now=now,
                    )
                return 0
        if Channel(row.channel) not in wanted:
            return await self._close(lease, now, Outcome("skipped", "turned off"))
        declared = self.notifier.events[notification.event]
        waited = now - as_utc(notification.created_at)
        lifetime = declared.push_ttl if row.channel == Channel.PUSH.value else None
        if waited > STALE_AFTER or (lifetime and waited >= timedelta(seconds=lifetime)):
            return await self._close(lease, now, Outcome("skipped", "stale"))
        target = (
            NtfyTarget(settings.ntfy_url, settings.ntfy_token or None)
            if settings is not None and settings.ntfy_url
            else None
        )
        outcome = await self._send(Channel(row.channel), notification, target, waited)
        if outcome.status == "retry":
            return await self._retry(lease, now, outcome)
        if outcome.status == "sent" and row.channel == Channel.PUSH.value:
            # Withdrawn while it was on its way: shown, so it goes back out as a withdraw.
            return await self._close(lease, now, outcome, recheck=notification.id)
        return await self._close(lease, now, outcome)

    async def _withdraw(self, lease: Lease, now: datetime, notification: Any) -> int:
        n, d = self.notifier.tables.notification, self.notifier.tables.delivery
        if self.push is None:
            return await self._close(lease, now, Outcome("sent", "push is off on this server"))
        async with self.sessions() as session:
            newer = await session.scalar(
                sa.select(n.id)
                .where(
                    n.user_id == notification.user_id,
                    n.tag == notification.tag,
                    n.withdrawn_at.is_(None),
                    sa.tuple_(n.created_at, n.id)
                    > sa.tuple_(notification.created_at, notification.id),
                    # Only a newer push the devices showed replaced this one;
                    # one still queued (quiet hours) has not, and may never.
                    sa.exists().where(
                        d.notification_id == n.id,
                        d.channel == Channel.PUSH.value,
                        d.status == "sent",
                    ),
                )
                .limit(1)
            )
        if newer is not None:
            return await self._close(lease, now, Outcome("sent", "replaced by a newer notification"))
        report = await self.push.withdraw(notification.user_id, notification.tag)
        if report.delivered:
            # A newer push of the tag shown meanwhile (by another replica,
            # after the check above) went with this withdraw: show it again.
            await self._reshow_newer(notification, now)
            return await self._close(lease, now, Outcome("sent"))
        if report.failed:
            return await self._retry(
                lease,
                now,
                Outcome("retry", f"{report.failed} push service(s) did not take the withdraw"),
                # Spent: closed, still `sent` (the push was shown), the error kept.
                exhausted_values={"finished_at": now},
            )
        return await self._close(lease, now, Outcome("sent", "no devices to withdraw from"))

    async def _reshow_newer(self, notification: Any, now: datetime) -> None:
        n, d = self.notifier.tables.notification, self.notifier.tables.delivery
        async with self.sessions() as session, session.begin():
            # Locked as a push's close locks its notification: one closing now
            # is waited for and then seen sent.
            newer = list(
                (
                    await session.execute(
                        sa.select(n.id)
                        .where(
                            n.user_id == notification.user_id,
                            n.tag == notification.tag,
                            n.withdrawn_at.is_(None),
                            sa.tuple_(n.created_at, n.id)
                            > sa.tuple_(notification.created_at, notification.id),
                        )
                        .with_for_update()
                    )
                ).scalars()
            )
            if not newer:
                return
            await session.execute(
                sa.update(d)
                .where(
                    d.notification_id.in_(newer),
                    d.channel == Channel.PUSH.value,
                    d.status == "sent",
                    d.available_at.is_(None),
                )
                .values(available_at=now, attempt_count=0, last_error=None)
                .execution_options(synchronize_session=False)
            )

    async def _retry(
        self,
        lease: Lease,
        now: datetime,
        outcome: Outcome,
        *,
        exhausted_values: dict[str, Any] | None = None,
    ) -> int:
        exhausted = (lease.attempts or 0) >= self.max_attempts
        spent = exhausted_values if exhausted_values is not None else _failed(now)
        async with self.sessions() as session, session.begin():
            await self.queue.fail(
                session,
                lease,
                error=outcome.error,
                values=spent if exhausted else None,
                now=now,
            )
        return 0

    async def _send(
        self, channel: Channel, notification: Any, ntfy: NtfyTarget | None, waited: timedelta
    ) -> Outcome:
        if channel is Channel.PUSH:
            if self.push is None:
                return Outcome("skipped", "push is off on this server")
            declared = self.notifier.events[notification.event]
            lifetime: dict[str, Any] = {}
            if declared.push_ttl is not None:
                # What is left of it: the queue (quiet hours, retries) used the rest.
                lifetime["ttl"] = max(0, declared.push_ttl - int(waited.total_seconds()))
            if declared.push_urgency is not None:
                lifetime["urgency"] = declared.push_urgency
            report = await self.push.send(
                notification.user_id,
                notification.title,
                notification.body,
                tag=notification.tag,
                url=notification.url,
                data={"notification": str(notification.id)},
                **lifetime,
            )
            if report.delivered:
                return Outcome("sent")
            if report.failed:
                return Outcome("retry", f"{report.failed} push service(s) did not accept it")
            return Outcome("skipped", "no devices")
        if channel is Channel.NTFY:
            if self.ntfy is None:
                return Outcome("skipped", "ntfy is off on this server")
            if ntfy is None:
                return Outcome("skipped", "no ntfy topic")
            result = await self.ntfy.send(
                ntfy, notification.title, notification.body, url=notification.url
            )
            return Outcome(result.status, result.error)
        return Outcome("skipped", f"no sender for {channel.value}")

    async def _close(
        self, lease: Lease, now: datetime, outcome: Outcome, *, recheck: Any = None
    ) -> int:
        """Close the row. With ``recheck`` (the notification of a push just
        shown) its row is locked first, as :meth:`Notifier.withdraw` locks
        it, and a withdraw that came meanwhile reopens the row at once."""

        values: dict[str, Any] = {
            "status": outcome.status,
            "finished_at": now,
            "last_error": outcome.error,
        }
        async with self.sessions() as session, session.begin():
            if recheck is not None:
                n = self.notifier.tables.notification
                withdrawn_at = await session.scalar(
                    sa.select(n.withdrawn_at).where(n.id == recheck).with_for_update()
                )
                if withdrawn_at is not None:
                    values["available_at"] = now
            done = await self.queue.complete(session, lease, values=values)
        return 1 if done else 0


__all__ = ["BATCH", "LEASE_SECONDS", "MAX_ATTEMPTS", "STALE_AFTER", "DeliveryWorker"]
