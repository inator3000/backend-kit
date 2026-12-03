"""Daily notices: once a day, at the time each account picked (09:00 until it
picks one) on its Preferences zone's clock, the application tells it what
each of its workspaces has for that day.

The kit does the clock and the once-a-day guarantee; the application says
what to tell (``tell``) and, optionally, which workspaces can have anything
to tell at all (``prefilter``, a cheap read that spares the claim)::

    class DailyNoticeSettings(DailyNoticeSettingsMixin, Base):
        __tablename__ = "daily_notice_settings"

    class DailyNoticeState(DailyNoticeStateMixin, Base):
        __tablename__ = "daily_notice_state"

    async def tell(db, notifier, *, user_id, workspace_id, name, day, today, instant) -> bool:
        ...  # notifier.notify(db, ...) for what this workspace has today
        return digest_told

    daily = DailyNotices(
        tell,
        settings=DailyNoticeSettings,
        state=DailyNoticeState,
        users=User,
        workspaces=Workspace,
        memberships=WorkspaceMembership,
    )
    notifications = notifications_for_installation(EVENTS, TABLES, get_session(), daily=daily, ...)
    # periodic_jobs() now has "daily-notices" (every 300 s) too.

Every look (:meth:`DailyNotices.run`):

- takes each account that is not disabled (``users.disabled_at``, when the
  class has it) whose time has come today on its zone's clock: the zone
  chosen in Preferences, else the one its browser reported, else the zone
  saved with its quiet hours (where a window is set), else ``default_time_zone``
  (:func:`~inator_backend_kit.preferences.preferred_time_zone`: the same
  ladder as quiet hours and a notification's dates, with a bottom of its own);
- a time in the day's last minutes can have no look between it and
  midnight: the looks up to two intervals after it, on the next day, still
  tell that day (the late look). A day missed beyond that is not caught up;
- skips the workspaces it has already told that day (no claim, no
  ``prefilter``);
- for each workspace the account is a member of (``prefilter`` permitting),
  claims the (account, workspace, day) and calls ``tell`` in one
  transaction of its own: a restart or a second replica never tells a day
  twice, and a ``tell`` that raises stores neither the claim nor its
  notifications (it is logged, and the next look tries again).

``tell`` gets the claimed ``day`` (for dedupe keys) and ``today``, the
account's date at the look (past midnight that is the next day: what is
due now), and the look's ``instant``; it answers whether it told a digest.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..datetimes import iana_timezone
from ..preferences import account_time_zone, preferred_time_zone
from .models import DEFAULT_SEND_AT, DEFAULT_TIME_ZONE

if TYPE_CHECKING:
    from .service import Notifier

LOGGER = logging.getLogger(__name__)

DAILY_JOB = "daily-notices"
# Seconds between two looks for accounts whose time has come.
DEFAULT_DAILY_INTERVAL_SECONDS = 300.0


class DailyTell(Protocol):
    """Stores the day's notices of one workspace for one account inside the
    caller's transaction (``notifier.notify``); whether a digest was told."""

    async def __call__(
        self,
        db: AsyncSession,
        notifier: Notifier,
        *,
        user_id: Any,
        workspace_id: UUID,
        name: str,
        day: date,
        today: date,
        instant: datetime,
    ) -> bool: ...


class DailyPrefilter(Protocol):
    """Whether the workspace can have anything to tell ``today``: a cheap
    read; false skips it without a claim."""

    async def __call__(self, db: AsyncSession, *, workspace_id: UUID, today: date) -> bool: ...


def due_day(instant: datetime, zone: ZoneInfo, send_at: time, late_look: timedelta) -> date | None:
    """The day whose notices are due at ``instant`` for an account that
    gets them at ``send_at`` on ``zone``'s clock: today once that time has
    come, yesterday within ``late_look`` after yesterday's time, else none."""

    local = instant.astimezone(zone)
    day = local.date()
    if local.time().replace(tzinfo=None) >= send_at:
        return day
    day -= timedelta(days=1)
    if instant - datetime.combine(day, send_at, tzinfo=zone) > late_look:
        return None
    return day


@dataclass(frozen=True)
class DailyNotices:
    """One application's daily notices: its ``tell`` and the classes it
    maps (:class:`~.models.DailyNoticeSettingsMixin`,
    :class:`~.models.DailyNoticeStateMixin`, and its users, workspaces with
    their ``name`` and memberships). See the module docstring."""

    tell: DailyTell
    settings: Any
    state: Any
    users: Any
    workspaces: Any
    memberships: Any
    prefilter: DailyPrefilter | None = None
    default_time_zone: str = DEFAULT_TIME_ZONE
    default_send_at: time = DEFAULT_SEND_AT
    interval_seconds: float = DEFAULT_DAILY_INTERVAL_SECONDS

    @property
    def late_look(self) -> timedelta:
        """How long after a day's time the next day's looks still tell it."""

        return timedelta(seconds=2 * self.interval_seconds)

    # -- one account's setting ------------------------------------------------

    async def send_at(self, db: AsyncSession, user_id: Any) -> time:
        s = self.settings
        chosen = (await db.execute(sa.select(s.send_at).where(s.user_id == user_id))).scalar_one_or_none()
        return chosen or self.default_send_at

    async def set_send_at(self, db: AsyncSession, user_id: Any, send_at: time) -> None:
        """Saves the account's time inside the caller's transaction."""

        from .service import _insert

        insert = _insert(db, self.settings).values(user_id=user_id, send_at=send_at)
        await db.execute(insert.on_conflict_do_update(index_elements=["user_id"], set_={"send_at": send_at}))

    async def time_zone(
        self, db: AsyncSession, user_id: Any, preferences_model: Any = None, saved_zone: str | None = None
    ) -> str:
        """The zone the account's time is on: its Preferences zone, with the
        zone saved with its quiet hours (``saved_zone``), else
        ``default_time_zone``, standing in when it has none."""

        fallback = saved_zone or self.default_time_zone
        if preferences_model is None:
            return fallback
        return await account_time_zone(db, preferences_model, user_id, fallback)

    async def view(
        self, db: AsyncSession, user_id: Any, preferences_model: Any = None, saved_zone: str | None = None
    ) -> dict[str, Any]:
        return {
            "send_at": await self.send_at(db, user_id),
            "time_zone": await self.time_zone(db, user_id, preferences_model, saved_zone),
        }

    # -- the look -------------------------------------------------------------

    async def claim(self, db: AsyncSession, user_id: Any, workspace_id: UUID, day: date) -> bool:
        """Takes ``day``'s notices of this account and workspace inside the
        caller's transaction; false when some run already took them (or a
        later day)."""

        state = self.state
        try:
            async with db.begin_nested():
                db.add(state(user_id=user_id, workspace_id=workspace_id, last_sent_on=day))
                await db.flush()
            return True
        except IntegrityError:
            pass
        taken = await db.execute(
            sa.update(state)
            .where(
                state.user_id == user_id,
                state.workspace_id == workspace_id,
                state.last_sent_on < day,
            )
            .values(last_sent_on=day)
            .execution_options(synchronize_session=False)
        )
        return taken.rowcount == 1

    async def _plans(
        self, db: AsyncSession, notifier: Notifier, instant: datetime
    ) -> list[tuple[Any, UUID, str, date, date]]:
        u, s = self.users, self.settings
        quiet = notifier.tables.settings
        preferences_model = notifier.preferences_model
        # The zone saved with the quiet hours counts only where a window is set:
        # a row made for an ntfy topic alone holds the column's default.
        saved = sa.case((quiet.quiet_from.is_not(None), quiet.time_zone), else_=None)
        query = (
            sa.select(u.id, s.send_at, saved)
            .outerjoin(s, s.user_id == u.id)
            .outerjoin(quiet, quiet.user_id == u.id)
        )
        if preferences_model is not None:
            p = preferences_model
            query = query.add_columns(p.time_zone, p.detected_time_zone).outerjoin(p, p.user_id == u.id)
        if hasattr(u, "disabled_at"):
            # A disabled account gets nothing, though its devices keep their subscriptions.
            query = query.where(u.disabled_at.is_(None))
        w, m, state = self.workspaces, self.memberships, self.state
        plans = []
        for row in list(await db.execute(query)):
            user_id, send_at = row[0], row[1] or self.default_send_at
            chosen, detected = (row[3], row[4]) if preferences_model is not None else (None, None)
            # The same ladder; the daily bottom: the zone saved with a window, else the app's.
            fallback = preferred_time_zone(row[2], None, self.default_time_zone)
            zone = iana_timezone(preferred_time_zone(chosen, detected, fallback))
            day = due_day(instant, zone, send_at, self.late_look)
            if day is None:
                continue
            # Told as of the look: notices stored past midnight say what is due now.
            today = instant.astimezone(zone).date()
            # A workspace already told this day is left alone until the next.
            memberships = await db.execute(
                sa.select(w.id, w.name)
                .join(m, m.workspace_id == w.id)
                .outerjoin(state, (state.user_id == user_id) & (state.workspace_id == w.id))
                .where(m.user_id == user_id, sa.or_(state.last_sent_on.is_(None), state.last_sent_on < day))
                .order_by(w.name, w.id)
            )
            for workspace_id, name in list(memberships):
                if self.prefilter is None or await self.prefilter(db, workspace_id=workspace_id, today=today):
                    plans.append((user_id, workspace_id, name, day, today))
        return plans

    async def run(
        self,
        notifier: Notifier,
        sessions: Callable[[], AsyncSession],
        *,
        now: datetime | None = None,
    ) -> int:
        """One look: stores every account's notices whose time has come;
        returns how many digests that told."""

        instant = now or notifier.clock()
        async with sessions() as db:
            plans = await self._plans(db, notifier, instant)
        digests = 0
        for user_id, workspace_id, name, day, today in plans:
            try:
                async with sessions() as db, db.begin():
                    if not await self.claim(db, user_id, workspace_id, day):
                        continue
                    digests += bool(
                        await self.tell(
                            db,
                            notifier,
                            user_id=user_id,
                            workspace_id=workspace_id,
                            name=name,
                            day=day,
                            today=today,
                            instant=instant,
                        )
                    )
            except Exception:
                LOGGER.exception("The daily notices of one workspace could not be stored")
        return digests


__all__ = [
    "DAILY_JOB",
    "DEFAULT_DAILY_INTERVAL_SECONDS",
    "DailyNotices",
    "DailyPrefilter",
    "DailyTell",
    "due_day",
]
