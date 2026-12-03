"""Telling a user something, and what they read back.

:meth:`Notifier.notify` runs in the producer's own transaction (an outbox):
the inbox row and one delivery row per channel the user wants commit with
the change that caused them, or not at all. The worker delivers the rest.

The routes' commands (:meth:`Notifier.set_read`, :meth:`Notifier.mark_all_read`,
:meth:`Notifier.save_preferences`) each own their transaction through a unit
of work and build their answer before it commits; the other methods never
commit.
"""

from __future__ import annotations

import base64
import binascii
import string
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from ..datetimes import iana_timezone
from ..ids import uuid7
from ..preferences import DateTimeFormatter, DateTimePreferences, account_time_zone, load_preferences
from ..uow import SQLAlchemyUnitOfWork, close_clean_read_transaction
from .errors import (
    DailyNoticesUnavailable,
    InvalidCursor,
    InvalidNtfySettings,
    InvalidQuietHours,
    NotificationNotFound,
    NtfyNotSet,
    UnknownChannel,
    UnknownEvent,
)
from .events import CHANNEL_LABELS, DELIVERED_CHANNELS, Channel, EventRegistry
from .models import (
    DEFAULT_TIME_ZONE,
    MAX_BODY_LENGTH,
    MAX_DEDUPE_KEY_LENGTH,
    MAX_TAG_LENGTH,
    MAX_TITLE_LENGTH,
    MAX_URL_LENGTH,
)
from .ntfy import NtfyResult, NtfySender, NtfyTarget, ntfy_origin, ntfy_token_problem
from .quiet import next_quiet_start, quiet_until

if TYPE_CHECKING:
    from .daily import DailyNotices

READ_RETENTION = timedelta(days=90)
UNREAD_RETENTION = timedelta(days=180)
DELIVERY_RETENTION = timedelta(days=14)
MAX_PER_USER = 500
MAX_PAGE = 50


def url_problem(url: str) -> str | None:
    """Why ``url`` is not a path on the application's own origin, or ``None``.

    The bell and the service worker open it on click, so another site must
    never pass (the same rule as the push sender's).
    """

    if len(url) > MAX_URL_LENGTH:
        return "url is too long"
    if any(ord(char) <= 0x20 or ord(char) == 0x7F for char in url):
        return "url must not contain spaces or control characters"
    if not url.startswith("/") or url.startswith("//") or "\\" in url:
        return "url must be a path on the application's origin, such as /maintenance"
    return None


def _clip(value: str, limit: int) -> str:
    value = value.strip()
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


class _Keep:
    def __repr__(self) -> str:
        return "KEEP"


KEEP: Any = _Keep()
"""``NtfyUpdate.token`` when the request left the token out: keep it."""


@dataclass(frozen=True)
class NtfyUpdate:
    """What Settings → Notifications sent for ntfy: ``url`` (``KEEP``; None
    or empty removes the topic and its token; a string replaces it) and
    ``token`` (``KEEP``; None or empty removes it; a string replaces it). A
    URL on another server than the saved one drops a kept token: it was that
    server's."""

    url: Any = KEEP
    token: Any = KEEP

    def __repr__(self) -> str:
        url = "KEEP" if self.url is KEEP else repr(self.url)
        token = "KEEP" if self.token is KEEP else ("set" if self.token else None)
        return f"NtfyUpdate(url={url}, token={token})"


@dataclass(frozen=True)
class NotificationTables:
    """The application's four mapped classes (see :mod:`.models`)."""

    notification: Any
    delivery: Any
    preference: Any
    settings: Any


@dataclass(frozen=True)
class QuietHours:
    quiet_from: time | None
    quiet_to: time | None
    time_zone: str = DEFAULT_TIME_ZONE


@dataclass(frozen=True)
class Page:
    items: Sequence[Any]
    next_cursor: str | None


def _encode_cursor(created_at: datetime, id_: UUID) -> str:
    raw = f"{created_at.astimezone(UTC).isoformat()}|{id_}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        stamp, id_ = raw.split("|", 1)
        return datetime.fromisoformat(stamp), UUID(id_)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise InvalidCursor() from None


class _Text(str):
    """An application's text in a template: written as it is, never parsed."""


class _DateTemplate(string.Formatter):
    def __init__(self, formatter: DateTimeFormatter) -> None:
        self._formatter = formatter

    def parse(self, format_string: str) -> Any:
        # No field inside a spec ({due:{item}}): a text would pick the format.
        for literal, field_name, spec, conversion in super().parse(format_string):
            if spec and ("{" in spec or "}" in spec):
                raise ValueError("a template field's spec takes no field")
            yield literal, field_name, spec, conversion

    def get_field(self, field_name: str, args: Any, kwargs: Any) -> Any:
        # A plain name only: no attribute or index lookups in a template.
        return kwargs[field_name], field_name

    def format_field(self, value: Any, format_spec: str) -> str:
        if isinstance(value, _Text):
            if format_spec:
                raise ValueError("a text field takes no spec")
            return str(value)
        return self._formatter.format(value, format_spec)

    def convert_field(self, value: Any, conversion: str | None) -> Any:
        if conversion is not None:
            raise ValueError("a template field takes no conversion")
        return value


def _render(
    template: str,
    dates: Mapping[str, date | datetime],
    texts: Mapping[str, str],
    formatter: DateTimeFormatter,
) -> str:
    shared = set(dates) & set(texts)
    if shared:
        raise ValueError(f"a name is either a date or a text: {sorted(shared)}")
    fields: dict[str, Any] = {name: _Text(value) for name, value in texts.items()}
    fields.update(dates)
    return _DateTemplate(formatter).vformat(template, (), fields)


def _insert(session: AsyncSession, table: Any) -> Any:
    name = session.get_bind().dialect.name
    return (postgresql if name == "postgresql" else sqlite).insert(table)


@dataclass
class Notifier:
    """One application's notifications: its event types, its tables, and
    the channels this server can deliver (push only with VAPID keys).
    ``clock`` is the time ``notify`` (given no ``now``) and the preferences
    view run at. ``preferences_model`` is the application's
    :mod:`~inator_backend_kit.preferences` class: the dates ``notify`` is
    given are written in each recipient's format and zone, and quiet hours
    are on the recipient's Preferences zone (the zone saved with them is the
    fallback). ``daily`` (:class:`~.daily.DailyNotices`) puts the time of
    the day's notices into Settings → Notifications."""

    events: EventRegistry
    tables: NotificationTables
    available: Collection[Channel] = field(default_factory=lambda: (Channel.INBOX,))
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC), repr=False)
    preferences_model: Any = None
    daily: DailyNotices | None = None

    # -- producing ---------------------------------------------------------

    async def notify(
        self,
        session: AsyncSession,
        *,
        user_id: Any,
        event: str,
        title: str,
        dedupe_key: str,
        body: str = "",
        url: str | None = None,
        tag: str | None = None,
        workspace_id: UUID | None = None,
        now: datetime | None = None,
        dates: Mapping[str, date | datetime] | None = None,
        texts: Mapping[str, str] | None = None,
    ) -> UUID | None:
        """Store a notification for ``user_id`` and queue its deliveries.

        Returns the new notification's id; ``None`` when the user turned every
        channel of ``event`` off or ``dedupe_key`` was already told. Nothing
        is committed: the caller's transaction carries it.

        With ``dates``, ``title`` and ``body`` are templates that name them:
        ``"Due {due:date}"``, ``"{slot:time}"``, ``"{slot:datetime}"``,
        ``"{due:weekday}"`` (``{{`` and ``}}`` are braces). Each is written as
        the recipient wants it (:meth:`formatter_for`), once, so the inbox,
        push and ntfy say the same. An instant is an aware ``datetime``; a
        ``date`` is a calendar day. A name ``dates`` lacks raises ``KeyError``.

        Data, not template (a name or a note from the database: a thing's
        name, a user's note) goes in ``texts`` and is named as ``{item}``: it is written as
        it is, braces and all, never read as template. Never put it into
        ``title`` or ``body`` themselves: a ``{`` or ``}`` in a name would
        then raise (``KeyError``/``ValueError``) and fail the caller's
        transaction. A text takes no spec; a name is a date or a text.
        """

        declared = self.events[event]
        if url is not None and (problem := url_problem(url)):
            raise ValueError(problem)
        if not dedupe_key or len(dedupe_key) > MAX_DEDUPE_KEY_LENGTH:
            raise ValueError(f"dedupe_key must be 1 to {MAX_DEDUPE_KEY_LENGTH} characters")
        if tag is not None and not 0 < len(tag) <= MAX_TAG_LENGTH:
            raise ValueError(f"tag must be 1 to {MAX_TAG_LENGTH} characters")
        now = now or self.clock()
        wanted = await self.channels_for(session, user_id, event)
        if not wanted:
            return None
        if dates is not None or texts is not None:
            formatter = await self.formatter_for(session, user_id)
            title = _render(title, dates or {}, texts or {}, formatter)
            body = _render(body, dates or {}, texts or {}, formatter)
        n = self.tables.notification
        # The inbox row is the deliveries' source even when the inbox is off;
        # it is then born read, so the bell never counts it.
        statement = (
            _insert(session, n)
            .values(
                id=uuid7(),
                user_id=user_id,
                workspace_id=workspace_id,
                event=declared.key,
                title=_clip(title, MAX_TITLE_LENGTH),
                body=_clip(body, MAX_BODY_LENGTH),
                url=url,
                dedupe_key=dedupe_key,
                tag=tag,
                created_at=now,
                read_at=None if Channel.INBOX in wanted else now,
            )
            .on_conflict_do_nothing(index_elements=["user_id", "dedupe_key"])
            .returning(n.id)
        )
        new_id = (await session.execute(statement)).scalar_one_or_none()
        if new_id is None:
            return None
        delivered = [channel for channel in DELIVERED_CHANNELS if channel in wanted]
        if delivered:
            quiet = await self.quiet_hours(session, user_id)
            start = quiet_until(now, iana_timezone(quiet.time_zone), quiet.quiet_from, quiet.quiet_to)
            for channel in delivered:
                session.add(
                    self.tables.delivery(
                        notification_id=new_id,
                        channel=channel.value,
                        status="pending",
                        available_at=start or now,
                        attempt_count=0,
                    )
                )
            await session.flush()
        return new_id

    async def withdraw(
        self,
        session: AsyncSession,
        *,
        user_id: Any,
        tag: str,
        now: datetime | None = None,
    ) -> int:
        """Take back ``user_id``'s notifications with ``tag`` that became
        wrong (an alarm that cleared); returns how many were withdrawn.

        Each stays in the inbox with ``withdrawn_at`` set, and read: the bell
        stops counting it. A push the devices already showed goes out again
        as a withdraw (:meth:`~inator_backend_kit.push.PushSender.withdraw`,
        at once, quiet hours or not); a push or ntfy message not sent yet is
        never sent. ntfy cannot take a message back. Nothing is committed:
        the caller's transaction carries it, as with :meth:`notify`.
        """

        if not tag or len(tag) > MAX_TAG_LENGTH:
            raise ValueError(f"tag must be 1 to {MAX_TAG_LENGTH} characters")
        now = now or self.clock()
        n, d = self.tables.notification, self.tables.delivery
        # The notification rows first: the worker closing a push locks them
        # first too, so a push in flight now is either requeued below or
        # seen withdrawn when the worker closes it.
        withdrawn = list(
            (
                await session.execute(
                    sa.update(n)
                    .where(n.user_id == user_id, n.tag == tag, n.withdrawn_at.is_(None))
                    .values(
                        withdrawn_at=now,
                        read_at=sa.case((n.read_at.is_(None), now), else_=n.read_at),
                    )
                    .returning(n.id)
                    .execution_options(synchronize_session=False)
                )
            ).scalars()
        )
        if not withdrawn:
            return 0
        await session.execute(
            sa.update(d)
            .where(
                d.notification_id.in_(withdrawn),
                d.channel == Channel.PUSH.value,
                d.status == "sent",
                d.available_at.is_(None),
            )
            .values(
                available_at=now,
                attempt_count=0,
                lease_token=None,
                lease_expires_at=None,
                last_error=None,
            )
            .execution_options(synchronize_session=False)
        )
        return len(withdrawn)

    async def formatter_for(self, session: AsyncSession, user_id: Any) -> DateTimeFormatter:
        """How ``user_id`` wants dates written: their preferences (all Auto
        without ``preferences_model``); without a zone of their own or their
        browser's, the zone of their quiet hours, else UTC."""

        preferences = (
            await load_preferences(session, self.preferences_model, user_id)
            if self.preferences_model is not None
            else DateTimePreferences()
        )
        fallback = "UTC"
        if preferences.time_zone is None and preferences.detected_time_zone is None:
            settings = self.tables.settings
            zone = (
                await session.execute(sa.select(settings.time_zone).where(settings.user_id == user_id))
            ).scalar_one_or_none()
            fallback = zone or fallback
        return DateTimeFormatter(preferences, fallback_time_zone=fallback)

    async def channels_for(self, session: AsyncSession, user_id: Any, event: str) -> set[Channel]:
        """The channels ``user_id`` gets ``event`` on, here and now."""

        declared = self.events[event]
        p = self.tables.preference
        chosen = dict(
            (
                await session.execute(
                    sa.select(p.channel, p.enabled).where(p.user_id == user_id, p.event == event)
                )
            ).all()
        )
        wanted = {
            channel
            for channel in Channel
            if channel in self.available and chosen.get(channel.value, declared.default(channel))
        }
        if Channel.NTFY in wanted and await self.ntfy_target(session, user_id) is None:
            # No topic URL: ntfy is simply off for this user.
            wanted.discard(Channel.NTFY)
        return wanted

    async def ntfy_target(self, session: AsyncSession, user_id: Any) -> NtfyTarget | None:
        """Where ``user_id``'s ntfy goes, or None when they set no topic URL."""

        s = self.tables.settings
        row = (
            await session.execute(sa.select(s.ntfy_url, s.ntfy_token).where(s.user_id == user_id))
        ).one_or_none()
        if row is None or not row.ntfy_url:
            return None
        return NtfyTarget(row.ntfy_url, row.ntfy_token or None)

    async def set_ntfy(self, session: AsyncSession, user_id: Any, update: NtfyUpdate) -> None:
        """Write a checked ``update`` (see :class:`NtfyUpdate`)."""

        saved = await self.ntfy_target(session, user_id)
        if update.url is KEEP:
            url = saved.url if saved is not None else None
        else:
            url = (update.url or "").strip() or None
        token: str | None
        if url is None:
            token = None
        elif update.token is KEEP:
            same_server = saved is not None and ntfy_origin(saved.url) == ntfy_origin(url)
            token = saved.token if same_server and saved is not None else None
        else:
            token = update.token or None
        values = {"ntfy_url": url, "ntfy_token": token}
        insert = _insert(session, self.tables.settings).values(user_id=user_id, **values)
        await session.execute(
            insert.on_conflict_do_update(
                index_elements=["user_id"], set_={**values, "updated_at": sa.func.now()}
            )
        )

    # -- preferences --------------------------------------------------------

    async def preferences(self, session: AsyncSession, user_id: Any) -> dict[str, dict[Channel, bool]]:
        p = self.tables.preference
        rows = (
            await session.execute(
                sa.select(p.event, p.channel, p.enabled).where(p.user_id == user_id)
            )
        ).all()
        chosen = {(event, channel): enabled for event, channel, enabled in rows}
        return {
            event.key: {
                channel: chosen.get((event.key, channel.value), event.default(channel))
                for channel in Channel
            }
            for event in self.events
        }

    async def set_preferences(
        self, session: AsyncSession, user_id: Any, choices: Mapping[str, Mapping[Channel, bool]]
    ) -> None:
        """Write ``choices``; a choice equal to the event's default removes
        the row, so a later change of the default reaches the user."""

        p = self.tables.preference
        for key, channels in choices.items():
            declared = self.events[key]
            for channel, enabled in channels.items():
                channel = Channel(channel)
                if enabled == declared.default(channel):
                    await session.execute(
                        sa.delete(p).where(
                            p.user_id == user_id, p.event == key, p.channel == channel.value
                        )
                    )
                    continue
                # One statement: two saves at once both land, the later one wins.
                insert = _insert(session, p).values(
                    user_id=user_id, event=key, channel=channel.value, enabled=enabled
                )
                await session.execute(
                    insert.on_conflict_do_update(
                        index_elements=["user_id", "event", "channel"],
                        set_={"enabled": insert.excluded.enabled, "updated_at": sa.func.now()},
                    )
                )

    async def _saved_zone(self, session: AsyncSession, user_id: Any) -> str | None:
        """The zone saved with the user's quiet hours; ``None`` without a
        window (a row made for an ntfy topic alone holds the column's default)."""

        row = await session.get(self.tables.settings, user_id)
        return row.time_zone if row is not None and row.quiet_from is not None else None

    async def quiet_hours(self, session: AsyncSession, user_id: Any) -> QuietHours:
        """The user's quiet hours on the zone they are held by: with
        ``preferences_model``, the user's Preferences zone (chosen, else their
        browser's), else the zone saved with the window."""

        row = await session.get(self.tables.settings, user_id)
        stored = row.time_zone if row is not None else DEFAULT_TIME_ZONE
        zone = (
            await account_time_zone(session, self.preferences_model, user_id, stored)
            if self.preferences_model is not None
            else stored
        )
        if row is None:
            return QuietHours(None, None, zone)
        return QuietHours(row.quiet_from, row.quiet_to, zone)

    async def set_quiet_hours(self, session: AsyncSession, user_id: Any, quiet: QuietHours) -> None:
        if (quiet.quiet_from is None) != (quiet.quiet_to is None):
            raise ValueError("quiet hours need both a start and an end, or neither")
        iana_timezone(quiet.time_zone)
        values = {
            "quiet_from": quiet.quiet_from,
            "quiet_to": quiet.quiet_to,
            "time_zone": quiet.time_zone,
        }
        insert = _insert(session, self.tables.settings).values(user_id=user_id, **values)
        await session.execute(
            insert.on_conflict_do_update(
                index_elements=["user_id"], set_={**values, "updated_at": sa.func.now()}
            )
        )

    # -- the inbox ----------------------------------------------------------

    async def page(
        self, session: AsyncSession, user_id: Any, *, cursor: str | None = None, limit: int = 20
    ) -> Page:
        n = self.tables.notification
        limit = max(1, min(limit, MAX_PAGE))
        query = sa.select(n).where(n.user_id == user_id)
        if cursor is not None:
            created_at, id_ = _decode_cursor(cursor)
            query = query.where(sa.tuple_(n.created_at, n.id) < sa.tuple_(created_at, id_))
        rows = list(
            (
                await session.execute(
                    query.order_by(n.created_at.desc(), n.id.desc()).limit(limit + 1)
                )
            ).scalars()
        )
        more = len(rows) > limit
        rows = rows[:limit]
        last = rows[-1] if more else None
        return Page(rows, _encode_cursor(last.created_at, last.id) if last is not None else None)

    async def unread(self, session: AsyncSession, user_id: Any) -> int:
        n = self.tables.notification
        return int(
            await session.scalar(
                sa.select(sa.func.count()).where(n.user_id == user_id, n.read_at.is_(None))
            )
            or 0
        )

    async def mark(self, session: AsyncSession, user_id: Any, id_: UUID, *, read: bool) -> bool:
        """Whether ``id_`` is one of ``user_id``'s (another user's is not found)."""

        n = self.tables.notification
        found = await session.scalar(sa.select(n.id).where(n.id == id_, n.user_id == user_id))
        if found is None:
            return False
        value = sa.func.coalesce(n.read_at, datetime.now(UTC)) if read else None
        await session.execute(
            sa.update(n).where(n.id == id_, n.user_id == user_id).values(read_at=value)
        )
        return True

    async def read_all(self, session: AsyncSession, user_id: Any, up_to: UUID | None = None) -> int:
        """Mark read every unread notification, or those no newer than
        ``up_to`` (what the user saw): one arriving meanwhile stays unread."""

        n = self.tables.notification
        where = [n.user_id == user_id, n.read_at.is_(None)]
        if up_to is not None:
            seen = (
                await session.execute(
                    sa.select(n.created_at, n.id).where(n.id == up_to, n.user_id == user_id)
                )
            ).one_or_none()
            if seen is None:
                return 0
            where.append(sa.tuple_(n.created_at, n.id) <= sa.tuple_(seen.created_at, seen.id))
        result = await session.execute(sa.update(n).where(*where).values(read_at=datetime.now(UTC)))
        return int(result.rowcount or 0)

    # -- the routes' commands -------------------------------------------------

    async def set_read(self, session: AsyncSession, user_id: Any, id_: UUID, *, read: bool) -> None:
        """Mark one of ``user_id``'s notifications read or unread;
        :class:`NotificationNotFound` for another account's or none."""

        async with SQLAlchemyUnitOfWork(session) as uow:
            if not await self.mark(uow.session, user_id, id_, read=read):
                raise NotificationNotFound()
            await uow.commit()

    async def mark_all_read(self, session: AsyncSession, user_id: Any, up_to: UUID | None) -> int:
        async with SQLAlchemyUnitOfWork(session) as uow:
            updated = await self.read_all(uow.session, user_id, up_to)
            await uow.commit()
        return updated

    async def preferences_view(
        self, session: AsyncSession, user_id: Any, *, ntfy: NtfySender | None = None
    ) -> dict[str, Any]:
        """Settings → Notifications for ``user_id``: each event's channels,
        the channels this server delivers, the quiet hours (with, at the
        notifier's ``clock``, when the window holding deliveries now ends,
        ``active_until``, and when the next one starts, ``next_start``) and,
        where the application has ``ntfy``, the caller's topic URL and
        whether a token is set (never the token)."""

        chosen = await self.preferences(session, user_id)
        quiet = await self.quiet_hours(session, user_id)
        now = self.clock()
        zone = iana_timezone(quiet.time_zone)
        target = await self.ntfy_target(session, user_id) if ntfy is not None else None
        return {
            "events": [
                {
                    "key": event.key,
                    "label": event.label,
                    "description": event.description,
                    "channels": {channel.value: on for channel, on in chosen[event.key].items()},
                }
                for event in self.events
            ],
            "channels": [
                {
                    "key": channel.value,
                    "label": CHANNEL_LABELS[channel],
                    "available": channel in self.available,
                }
                for channel in Channel
            ],
            "quiet_hours": {
                "quiet_from": quiet.quiet_from,
                "quiet_to": quiet.quiet_to,
                "time_zone": quiet.time_zone,
                # The rule a delivery is held by (notify, the worker), so the
                # page says what the server does.
                "active_until": quiet_until(now, zone, quiet.quiet_from, quiet.quiet_to),
                "next_start": next_quiet_start(now, zone, quiet.quiet_from, quiet.quiet_to),
            },
            "ntfy": (
                {
                    "url": target.url if target is not None else None,
                    "token_set": bool(target is not None and target.token),
                }
                if ntfy is not None
                else None
            ),
            # The time of the day's notices and the zone it is on; None: this
            # application sends none.
            "daily": (
                await self.daily.view(session, user_id, self.preferences_model, await self._saved_zone(session, user_id))
                if self.daily is not None
                else None
            ),
        }

    async def save_preferences(
        self,
        session: AsyncSession,
        user_id: Any,
        events: Mapping[str, Mapping[str, bool]],
        quiet: QuietHours | None = None,
        *,
        ntfy: NtfySender | None = None,
        ntfy_update: NtfyUpdate | None = None,
        daily_send_at: time | None = None,
    ) -> dict[str, Any]:
        """Save what Settings → Notifications sent and answer the saved view,
        built before the commit: an answer that cannot be built saves
        nothing. ``ntfy_update`` is checked against ``ntfy``'s policy (no
        DNS here; the sender checks again before each publish)."""

        choices: dict[str, dict[Channel, bool]] = {}
        for key, channels in events.items():
            if key not in self.events:
                raise UnknownEvent(key)
            choices[key] = {}
            for name, on in channels.items():
                try:
                    choices[key][Channel(name)] = on
                except ValueError:
                    raise UnknownChannel(name) from None
        if quiet is not None:
            if (quiet.quiet_from is None) != (quiet.quiet_to is None):
                raise InvalidQuietHours("Quiet hours need both a start and an end, or neither")
            try:
                iana_timezone(quiet.time_zone)
            except ValueError:
                raise InvalidQuietHours("Unknown time zone") from None
        if daily_send_at is not None and self.daily is None:
            raise DailyNoticesUnavailable()
        if ntfy_update is not None:
            if ntfy is None:
                raise InvalidNtfySettings("ntfy is not available here")
            url = "" if ntfy_update.url is KEEP else (ntfy_update.url or "").strip()
            if url and (problem := ntfy.url_problem(url)):
                raise InvalidNtfySettings(problem)
            token = ntfy_update.token
            if isinstance(token, str) and token and (problem := ntfy_token_problem(token)):
                raise InvalidNtfySettings(problem)
        async with SQLAlchemyUnitOfWork(session) as uow:
            await self.set_preferences(uow.session, user_id, choices)
            if quiet is not None:
                await self.set_quiet_hours(uow.session, user_id, quiet)
            if ntfy_update is not None:
                await self.set_ntfy(uow.session, user_id, ntfy_update)
            if daily_send_at is not None and self.daily is not None:
                await self.daily.set_send_at(uow.session, user_id, daily_send_at)
            view = await self.preferences_view(uow.session, user_id, ntfy=ntfy)
            await uow.commit()
        return view

    async def send_ntfy_test(
        self, session: AsyncSession, user_id: Any, ntfy: NtfySender, title: str, body: str
    ) -> NtfyResult:
        """Publish a test message to the caller's saved topic URL;
        ``NtfyNotSet`` without one."""

        target = await self.ntfy_target(session, user_id)
        # Up to the sender's timeout on the user's server: not inside the
        # read transaction signing in opened, nor holding its connection.
        await close_clean_read_transaction(session)
        if target is None:
            raise NtfyNotSet()
        return await ntfy.send(target, title, body)

    async def forget(self, session: AsyncSession, user_id: Any, workspace_id: UUID) -> int:
        """Delete what ``user_id`` was told about ``workspace_id``, with its
        queued deliveries: call it when their membership ends, so a former
        member keeps no names from it. Returns the notifications deleted."""

        n = self.tables.notification
        result = await session.execute(
            sa.delete(n).where(n.user_id == user_id, n.workspace_id == workspace_id)
        )
        return int(result.rowcount or 0)

    # -- retention ----------------------------------------------------------

    async def prune(self, session: AsyncSession, *, now: datetime | None = None) -> int:
        """Delete what retention lets go; returns the notifications deleted."""

        now = now or datetime.now(UTC)
        n, d = self.tables.notification, self.tables.delivery
        deleted = 0
        result = await session.execute(
            sa.delete(n).where(
                sa.or_(
                    sa.and_(n.read_at.is_not(None), n.created_at < now - READ_RETENTION),
                    n.created_at < now - UNREAD_RETENTION,
                )
            )
        )
        deleted += int(result.rowcount or 0)
        ranked = (
            sa.select(
                n.id,
                sa.func.row_number()
                .over(partition_by=n.user_id, order_by=(n.created_at.desc(), n.id.desc()))
                .label("place"),
            )
        ).subquery()
        result = await session.execute(
            sa.delete(n).where(
                n.id.in_(sa.select(ranked.c.id).where(ranked.c.place > MAX_PER_USER))
            )
        )
        deleted += int(result.rowcount or 0)
        # A push shown for a tagged notification that still stands is kept:
        # withdrawing it later finds the row to send the withdraw through.
        shown_and_standing = sa.and_(
            d.channel == Channel.PUSH.value,
            d.status == "sent",
            sa.exists().where(
                n.id == d.notification_id, n.tag.is_not(None), n.withdrawn_at.is_(None)
            ),
        )
        await session.execute(
            sa.delete(d).where(
                d.available_at.is_(None),
                sa.func.coalesce(d.finished_at, d.created_at) < now - DELIVERY_RETENTION,
                sa.not_(shown_and_standing),
            )
        )
        return deleted


__all__ = [
    "DELIVERY_RETENTION",
    "KEEP",
    "MAX_PAGE",
    "MAX_PER_USER",
    "READ_RETENTION",
    "UNREAD_RETENTION",
    "NotificationTables",
    "Notifier",
    "NtfyUpdate",
    "Page",
    "QuietHours",
    "url_problem",
]
