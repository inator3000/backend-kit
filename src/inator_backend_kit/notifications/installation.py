"""One installation's notifications, wired: the channels it delivers, the
delivery worker and the daily prune as periodic jobs, the routes, and the
senders' shutdown.

The application keeps what is its own: its events (an :class:`EventRegistry`),
its four tables, its producers calling :meth:`Notifier.notify`, and the
FastAPI dependencies the routes take::

    push = push_for_installation(get_session(), PushSubscription)
    notifications = notifications_for_installation(EVENTS, TABLES, get_session(), push=push)

    api.include_router(notifications.router(get_db, get_current_user))
    api.include_router(push.router(get_current_user, test_body="..."))

    # lifespan
    await workers.start({**app_jobs, **notifications.periodic_jobs()})
    ...
    await workers.stop()
    await notifications.aclose()   # closes the push and ntfy senders
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter
from sqlalchemy.ext.asyncio import AsyncSession

from ..background_workers import PeriodicJob
from ..env import _source
from .daily import DAILY_JOB, DailyNotices
from .events import Channel, EventRegistry
from .ntfy import NtfySender, ntfy_policy_from_env
from .router import NotificationsRouterConfig, create_notifications_router
from .service import NotificationTables, Notifier
from .worker import DeliveryWorker

if TYPE_CHECKING:
    from ..push.installation import InstallationPush

PUBLIC_ORIGIN_ENV = "BROWSER_SESSION_PUBLIC_ORIGIN"
DELIVERY_JOB = "notification-delivery"
PRUNE_JOB = "notification-prune"
# Seconds between two looks for queued deliveries.
DEFAULT_DELIVERY_INTERVAL_SECONDS = 10.0
DEFAULT_PRUNE_INTERVAL_SECONDS = 86_400.0


def ntfy_sender_from_env(environ: Mapping[str, str] | None = None) -> NtfySender:
    """An :class:`NtfySender` with the operator's network policy
    (``NTFY_ALLOWED_NETWORKS``, ``NTFY_BLOCKED_NETWORKS``) whose links open
    the application at ``BROWSER_SESSION_PUBLIC_ORIGIN``. A bad entry refuses
    to start, naming the variable."""

    source = _source(environ)
    return NtfySender(
        ntfy_policy_from_env(source),
        public_origin=source.get(PUBLIC_ORIGIN_ENV, "").strip() or None,
    )


@dataclass
class InstallationNotifications:
    """One installation's notifier with the senders and jobs around it.

    Build it with :func:`notifications_for_installation`.
    """

    notifier: Notifier
    sessions: Callable[[], AsyncSession]
    push: InstallationPush | None = None
    ntfy: NtfySender | None = None
    _closed: bool = field(default=False, init=False, repr=False)

    @cached_property
    def delivery_worker(self) -> DeliveryWorker:
        return DeliveryWorker(
            self.notifier,
            self.sessions,
            self.push.sender if self.push is not None else None,
            ntfy=self.ntfy,
        )

    async def deliver(self) -> int:
        """One delivery round (what the delivery job runs)."""

        return await self.delivery_worker.run_once()

    async def daily_look(self) -> int:
        """One look for the daily notices whose time has come (what the
        daily-notices job runs); 0 without daily notices."""

        daily = self.notifier.daily
        if daily is None:
            return 0
        return await daily.run(self.notifier, self.sessions)

    async def prune(self) -> int:
        """Forget old notifications and finished deliveries, in one transaction."""

        async with self.sessions() as session, session.begin():
            return await self.notifier.prune(session)

    def periodic_jobs(
        self,
        *,
        delivery_interval_seconds: float = DEFAULT_DELIVERY_INTERVAL_SECONDS,
        delivery_initial_delay_seconds: float = 10.0,
        prune_interval_seconds: float = DEFAULT_PRUNE_INTERVAL_SECONDS,
        prune_initial_delay_seconds: float = 600.0,
        daily_initial_delay_seconds: float = 30.0,
    ) -> dict[str, PeriodicJob]:
        """The delivery worker and the daily prune, for ``SupervisedWorkers.start``;
        with daily notices also their look, every ``DailyNotices.interval_seconds``."""

        async def deliver() -> None:
            await self.deliver()

        async def prune() -> None:
            await self.prune()

        async def daily_look() -> None:
            await self.daily_look()

        jobs = {
            DELIVERY_JOB: PeriodicJob(
                DELIVERY_JOB,
                deliver,
                delivery_interval_seconds,
                initial_delay_seconds=delivery_initial_delay_seconds,
            ),
            PRUNE_JOB: PeriodicJob(
                PRUNE_JOB,
                prune,
                prune_interval_seconds,
                initial_delay_seconds=prune_initial_delay_seconds,
            ),
        }
        daily = self.notifier.daily
        if daily is not None:
            jobs[DAILY_JOB] = PeriodicJob(
                DAILY_JOB,
                daily_look,
                daily.interval_seconds,
                initial_delay_seconds=daily_initial_delay_seconds,
            )
        return jobs

    def router(
        self,
        get_db: Callable[..., Any],
        get_current_user: Callable[..., Any],
        *,
        user_id: Callable[[Any], Any] = lambda user: user.id,
        ntfy_test_title: str = "ntfy is on",
        ntfy_test_body: str = "This topic will get your notifications.",
        prefix: str = "/notifications",
    ) -> APIRouter:
        """The kit's notification routes, with ntfy settings when ntfy is on."""

        return create_notifications_router(
            NotificationsRouterConfig(
                notifier=self.notifier,
                get_db=get_db,
                get_current_user=get_current_user,
                user_id=user_id,
                ntfy=self.ntfy,
                ntfy_test_title=ntfy_test_title,
                ntfy_test_body=ntfy_test_body,
            ),
            prefix=prefix,
        )

    async def aclose(self) -> None:
        """Close the push and ntfy senders' HTTP clients (once; call after the
        workers stopped). Each is closed even when the other one fails."""

        if self._closed:
            return
        self._closed = True
        try:
            if self.push is not None:
                await self.push.aclose()
        finally:
            if self.ntfy is not None:
                await self.ntfy.aclose()


def notifications_for_installation(
    events: EventRegistry,
    tables: NotificationTables,
    sessions: Callable[[], AsyncSession],
    *,
    push: InstallationPush | None = None,
    ntfy: NtfySender | bool = True,
    environ: Mapping[str, str] | None = None,
    preferences_model: Any = None,
    daily: DailyNotices | None = None,
) -> InstallationNotifications:
    """The installation's notifications on ``tables``.

    The channels follow what is configured: the inbox always, Web Push with
    ``push`` (:func:`~inator_backend_kit.push.push_for_installation`), ntfy
    unless ``ntfy=False`` (``True`` builds :func:`ntfy_sender_from_env`; each
    account sets its own topic). ``sessions`` makes an ``AsyncSession``.
    ``preferences_model`` (:mod:`~inator_backend_kit.preferences`) writes the
    dates a notification names in each recipient's format and zone, and puts
    quiet hours and ``daily`` on their Preferences zone. ``daily``
    (:class:`~.daily.DailyNotices`) adds the daily-notices job and the time
    of the day's notices to the preferences routes.
    """

    channels = [Channel.INBOX]
    if push is not None:
        channels.append(Channel.PUSH)
    ntfy_sender: NtfySender | None
    if ntfy is True:
        ntfy_sender = ntfy_sender_from_env(environ)
    elif ntfy is False:
        ntfy_sender = None
    else:
        ntfy_sender = ntfy
    if ntfy_sender is not None:
        channels.append(Channel.NTFY)
    return InstallationNotifications(
        notifier=Notifier(
            events,
            tables,
            available=tuple(channels),
            preferences_model=preferences_model,
            daily=daily,
        ),
        sessions=sessions,
        push=push,
        ntfy=ntfy_sender,
    )


__all__ = [
    "DEFAULT_DELIVERY_INTERVAL_SECONDS",
    "DEFAULT_PRUNE_INTERVAL_SECONDS",
    "DELIVERY_JOB",
    "PRUNE_JOB",
    "InstallationNotifications",
    "notifications_for_installation",
    "ntfy_sender_from_env",
]
