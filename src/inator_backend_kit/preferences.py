"""Date and time preferences: how one account wants dates and times written.

Four choices, each ``auto`` until the account picks something else:

- ``date_format``: ``auto`` (the browser locale's), ``named`` (24 Oct 2026),
  ``dotted`` (24.10.2026) or ``iso`` (2026-10-24) — the UI kit's
  ``useDateTimeFormat`` set;
- ``clock``: ``auto`` (the locale's), ``24h`` or ``12h``;
- ``week_start``: ``auto`` (the locale's region), ``mon``, ``sun`` or ``sat``;
- ``time_zone``: ``None`` (the browser's) or an IANA name.

"Auto" means the browser's, which a server cannot see, so the UI kit reports
the browser's zone and locale (``detected_time_zone``, ``detected_locale``)
whenever they differ from what the account holds; the server's
:class:`DateTimeFormatter` resolves Auto with them.

The application owns the mapped class and its migration (one row per account,
none until the first change)::

    class UserPreferences(UUIDv7UserPreferencesMixin, Base):
        __tablename__ = "user_preferences"

    app.include_router(
        create_preferences_router(PreferencesRouterConfig(
            model=UserPreferences, get_db=get_db, get_current_user=get_current_user,
        )),
        prefix="/api",
    )

``PATCH /auth/preferences`` changes the fields it names (``time_zone: null``
goes back to Auto) and answers all of them; :func:`preferences_me_extra` adds
``preferences`` to ``/auth/me``. Notifications take ``preferences_model`` and
write the dates they name in the recipient's format and zone (see
``Notifier.notify``'s ``dates``).

A new account's Auto starts from what its sign-up named: the locale is the
registration's ``locale`` (for API clients and forms that name it), else the
request's ``Accept-Language`` (every browser sends it); the zone is the
request's ``X-Timezone``. The account routes store them as
``detected_locale`` and ``detected_time_zone`` when
``AuthConfig.preferences_model`` is set or ``me_extra_fn`` is
:func:`preferences_me_extra`'s (:func:`signup_locale`,
:meth:`SQLPreferences.seed_detected`), so a notice written before the
browser's first report is already in the account's way; the browser's reports
replace them as before. An SSO first sign-in has the locale only: the
provider's redirect back carries no ``X-Timezone``.

The viewer's "today": the UI kit's API client (2.40.0, ui-kit #385) names the
page's zone in ``X-Timezone`` on every request (the zone chosen in Settings, else the
browser's). :func:`request_time_zone` and :func:`request_today` turn it into
the zone a request's days are counted in, with the account's preferences
(:func:`create_request_time_zone_dependency` loads them for a route).
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, fields
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, StringConstraints, create_model, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import HTTPConnection

from .api_models import StrictResponseModel
from .datetimes import IanaTimezoneName, InvalidTimezoneError, canonical_timezone_name, iana_timezone
from .preferences_models import (
    CLOCKS,
    DATE_FORMATS,
    MAX_LOCALE_LENGTH,
    WEEK_STARTS,
    IntegerUserPreferencesMixin,
    UUIDv7UserPreferencesMixin,
)
from .uow import SQLAlchemyUnitOfWork
from .validation import StrictRequestModel

# A BCP 47 tag as browsers report it (``en-US``, ``zh-Hant-TW``); nothing a
# template or a log line could be tricked by.
_LOCALE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8}){0,4}$")
FALLBACK_TIME_ZONE = "UTC"
# The request header the UI kit's API client names the page's zone in.
TIME_ZONE_HEADER = "X-Timezone"
# The longest zone a header may name: the preferences' column width. Longer
# values are not parsed at all.
_MAX_HEADER_TIME_ZONE = 64
# The longest Accept-Language header read for a sign-up's locale; longer ones
# are not parsed at all (browsers send well under 200 characters).
_MAX_ACCEPT_LANGUAGE = 1024
# Where preferences_me_extra leaves its model, so the account routes find the
# preferences table without another setting.
PREFERENCES_MODEL_ATTRIBUTE = "__inator_preferences_model__"

DateFormat = Literal["auto", "named", "dotted", "iso"]
Clock = Literal["auto", "24h", "12h"]
WeekStart = Literal["auto", "mon", "sun", "sat"]
LocaleTag = Annotated[str, StringConstraints(max_length=MAX_LOCALE_LENGTH, pattern=_LOCALE.pattern)]


# -- the preferences --------------------------------------------------------------


@dataclass(frozen=True)
class DateTimePreferences:
    """One account's choices; every field defaults to Auto. Raises
    ``ValueError`` for a value outside the choices or an unknown zone."""

    date_format: str = "auto"
    clock: str = "auto"
    week_start: str = "auto"
    time_zone: str | None = None
    detected_time_zone: str | None = None
    detected_locale: str | None = None

    def __post_init__(self) -> None:
        for name, allowed in (("date_format", DATE_FORMATS), ("clock", CLOCKS), ("week_start", WEEK_STARTS)):
            if getattr(self, name) not in allowed:
                raise ValueError(f"{name} must be one of {', '.join(allowed)}")
        for name in ("time_zone", "detected_time_zone"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, canonical_timezone_name(value))
        locale = self.detected_locale
        if locale is not None and (len(locale) > MAX_LOCALE_LENGTH or not _LOCALE.fullmatch(locale)):
            raise ValueError("detected_locale must be a BCP 47 language tag")

    @property
    def effective_time_zone(self) -> str:
        """The zone instants are shown in: the chosen one, else the browser's, else UTC."""

        return self.time_zone or self.detected_time_zone or FALLBACK_TIME_ZONE

    def as_dict(self) -> dict[str, str | None]:
        return {item.name: getattr(self, item.name) for item in fields(self)}


_FIELDS = tuple(item.name for item in fields(DateTimePreferences))


def _from_row(row: Any) -> DateTimePreferences:
    if row is None:
        return DateTimePreferences()
    return DateTimePreferences(**{name: getattr(row, name) for name in _FIELDS})


async def load_preferences(db: AsyncSession, model: type, user_id: Any) -> DateTimePreferences:
    """``user_id``'s preferences; all Auto without a row."""

    row = (await db.execute(select(model).where(model.user_id == user_id))).scalar_one_or_none()
    return _from_row(row)


# -- what Auto means where -----------------------------------------------------------

# Auto, written in English on the server: the browser locale's medium date
# where it is numeric or English (en-US "Oct 24, 2026", en-GB "24 Oct 2026",
# de "24.10.2026", ja "2026/10/24" as ISO), "24 Oct 2026" elsewhere.
_MONTH_FIRST_REGIONS = frozenset({"US", "PH", "PR", "UM", "VI", "AS", "GU", "MP", "CA", "FM", "MH", "PW"})
_YEAR_FIRST_LANGUAGES = frozenset({"zh", "ja", "ko", "hu", "lt", "mn"})
_DOTTED_LANGUAGES = frozenset({
    "de", "ru", "uk", "be", "pl", "cs", "sk", "fi", "nb", "no", "nn", "da", "tr", "et", "lv",
    "ro", "hr", "sr", "sl", "bg", "kk", "az", "hy", "ka", "is", "sq", "mk", "bs",
})
# Locales whose own clock is 12-hour.
_TWELVE_HOUR_LANGUAGES = frozenset({"ar", "hi", "ko", "bn", "ur", "fil", "ta", "te", "mr", "gu", "kn", "ml", "pa"})
_TWENTY_FOUR_HOUR_ENGLISH_REGIONS = frozenset({"GB", "IE", "ZA", "150", "DE", "NL", "SE", "FI", "AT", "CH", "BE", "DK", "IL", "MT"})
# CLDR's first day of the week by region (Monday elsewhere).
_SUNDAY_REGIONS = frozenset({
    "AG", "AS", "BD", "BR", "BS", "BT", "BW", "BZ", "CA", "CO", "DM", "DO", "ET", "GT", "GU", "HK",
    "HN", "ID", "IL", "IN", "JM", "JP", "KE", "KH", "KR", "LA", "MH", "MM", "MO", "MT", "MX", "MZ",
    "NI", "NP", "PA", "PE", "PH", "PK", "PR", "PT", "PY", "SA", "SG", "SV", "TH", "TT", "TW", "UM",
    "US", "VE", "VI", "WS", "YE", "ZA", "ZW",
})
_SATURDAY_REGIONS = frozenset({"AF", "BH", "DJ", "DZ", "EG", "IQ", "IR", "JO", "KW", "LY", "OM", "QA", "SD", "SY"})
# A tag without a region stands for its language's likeliest one.
_LIKELY_REGION = {
    "en": "US", "ar": "EG", "fa": "IR", "he": "IL", "ja": "JP", "ko": "KR", "pt": "BR", "hi": "IN",
    "th": "TH", "zh": "CN", "de": "DE", "fr": "FR", "es": "ES", "uk": "UA", "ru": "RU",
}
_WEEKDAYS = {"mon": 0, "sat": 5, "sun": 6}


def _language_region(locale: str | None) -> tuple[str | None, str | None]:
    if not locale:
        return None, None
    parts = locale.replace("_", "-").split("-")
    language = parts[0].lower()
    region = next((part.upper() for part in parts[1:] if len(part) == 2 or part.isdigit()), None)
    return language, region or _LIKELY_REGION.get(language)


SHORT_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
SHORT_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


# -- the formatter --------------------------------------------------------------------


class DateTimeFormatter:
    """Writes dates and times as one account wants them.

    An aware ``datetime`` is an instant, shown on the account's zone's clock
    (a naive one is read as UTC, as the database hands them); a ``date`` is a
    calendar day, the same day in every zone. ``None`` is ``empty``.
    ``fallback_time_zone`` stands in when the account chose no zone and its
    browser reported none.
    """

    def __init__(self, preferences: DateTimePreferences, *, fallback_time_zone: str = FALLBACK_TIME_ZONE) -> None:
        self.preferences = preferences
        self.time_zone = preferences.time_zone or preferences.detected_time_zone or fallback_time_zone
        self._zone = iana_timezone(self.time_zone)
        language, region = _language_region(preferences.detected_locale)
        self._language, self._region = language, region

    # -- what Auto resolves to

    @property
    def date_format(self) -> str:
        """The date format in effect: ``us`` (Oct 24, 2026) is Auto's month-first form."""

        if self.preferences.date_format != "auto":
            return self.preferences.date_format
        language, region = self._language, self._region
        if language is None:
            return "named"
        if language == "en" and region in _MONTH_FIRST_REGIONS:
            return "us"
        if language in _YEAR_FIRST_LANGUAGES:
            return "iso"
        if language in _DOTTED_LANGUAGES:
            return "dotted"
        return "named"

    @property
    def twelve_hour(self) -> bool:
        if self.preferences.clock != "auto":
            return self.preferences.clock == "12h"
        language, region = self._language, self._region
        if language == "en":
            return region not in _TWENTY_FOUR_HOUR_ENGLISH_REGIONS
        if language == "zh":
            return region == "TW"
        return language in _TWELVE_HOUR_LANGUAGES

    @property
    def first_weekday(self) -> int:
        """The first day of the week, as ``date.weekday()`` counts (0 Monday, 6 Sunday)."""

        if self.preferences.week_start != "auto":
            return _WEEKDAYS[self.preferences.week_start]
        region = self._region
        if region in _SUNDAY_REGIONS:
            return 6
        if region in _SATURDAY_REGIONS:
            return 5
        return 0

    def week_start(self, day: date) -> date:
        """The first day of the week ``day`` is in."""

        return day - timedelta(days=(day.weekday() - self.first_weekday) % 7)

    # -- writing

    def local(self, value: datetime) -> datetime:
        """``value`` on the account's zone's clock."""

        aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return aware.astimezone(self._zone)

    def _day(self, value: date | datetime) -> date:
        return self.local(value).date() if isinstance(value, datetime) else value

    def date(self, value: date | datetime | None, *, weekday: bool = False, empty: str = "—") -> str:
        if value is None:
            return empty
        day = self._day(value)
        style = self.date_format
        if style == "us":
            text = f"{SHORT_MONTHS[day.month - 1]} {day.day}, {day.year}"
        elif style == "named":
            text = f"{day.day} {SHORT_MONTHS[day.month - 1]} {day.year}"
        elif style == "dotted":
            text = f"{day.day:02d}.{day.month:02d}.{day.year}"
        else:
            text = f"{day.year:04d}-{day.month:02d}-{day.day:02d}"
        return f"{SHORT_WEEKDAYS[day.weekday()]}, {text}" if weekday else text

    def time(
        self, value: datetime | None, *, seconds: bool = False, zone_name: bool = False, empty: str = "—"
    ) -> str:
        if value is None:
            return empty
        moment = self.local(value)
        tail = f":{moment.second:02d}" if seconds else ""
        if self.twelve_hour:
            hour = moment.hour % 12 or 12
            text = f"{hour}:{moment.minute:02d}{tail} {'AM' if moment.hour < 12 else 'PM'}"
        else:
            text = f"{moment.hour:02d}:{moment.minute:02d}{tail}"
        return f"{text} {moment.tzname()}" if zone_name else text

    def datetime(
        self,
        value: datetime | None,
        *,
        weekday: bool = False,
        seconds: bool = False,
        zone_name: bool = False,
        empty: str = "—",
    ) -> str:
        if value is None:
            return empty
        separator = " " if self.date_format == "iso" else ", "
        return separator.join(
            (self.date(value, weekday=weekday), self.time(value, seconds=seconds, zone_name=zone_name))
        )

    def format(self, value: date | datetime | None, spec: str = "") -> str:
        """``value`` by a template field's spec: ``date``, ``weekday`` (the
        date after its weekday), ``time``, ``datetime`` (the default for an
        instant) or empty (a calendar day's date)."""

        if spec == "":
            spec = "datetime" if isinstance(value, datetime) else "date"
        if spec == "date":
            return self.date(value)
        if spec == "weekday":
            return self.date(value, weekday=True)
        if not (value is None or isinstance(value, datetime)):
            raise ValueError(f"a calendar day has no {spec}")
        if spec == "time":
            return self.time(value)
        if spec == "datetime":
            return self.datetime(value)
        raise ValueError(f"unknown date spec {spec!r}: use date, weekday, time or datetime")


# -- storing ------------------------------------------------------------------------


class SQLPreferences:
    """The preferences table in one session; nothing here commits."""

    def __init__(self, session: AsyncSession, model: type) -> None:
        self._db = session
        self._model = model

    async def change(self, user_id: Any, values: dict[str, Any]) -> None:
        """Set ``values`` on ``user_id``'s row, made on the first change: one
        statement, so two first changes at once leave one row."""

        model = self._model
        dialect = postgresql if self._db.get_bind().dialect.name == "postgresql" else sqlite
        insert = dialect.insert(model).values(user_id=user_id, **values)
        await self._db.execute(
            insert.on_conflict_do_update(
                index_elements=[model.user_id],
                set_={**{name: getattr(insert.excluded, name) for name in values}, "updated_at": func.now()},
            )
        )

    async def seed_detected(
        self, user_id: Any, *, locale: str | None = None, time_zone: str | None = None
    ) -> None:
        """A new account's browser locale and zone as its sign-up named them.

        The row is made with every choice on Auto; a row that exists keeps
        its choices, and each of the two it already holds. ``None`` stores
        nothing. ``ValueError`` for a malformed locale or an unknown zone.
        """

        given = {
            name: value
            for name, value in (("detected_locale", locale), ("detected_time_zone", time_zone))
            if value is not None
        }
        if not given:
            return
        # Checked (and the zone made canonical) as a whole first.
        checked = DateTimePreferences(**given)
        values = {name: getattr(checked, name) for name in given}
        model = self._model
        dialect = postgresql if self._db.get_bind().dialect.name == "postgresql" else sqlite
        insert = dialect.insert(model).values(user_id=user_id, **values)
        await self._db.execute(
            insert.on_conflict_do_update(
                index_elements=[model.user_id],
                set_={
                    **{
                        name: func.coalesce(getattr(model, name), getattr(insert.excluded, name))
                        for name in values
                    },
                    "updated_at": func.now(),
                },
            )
        )


class PreferencesService:
    """The one command, in its own unit of work on the request's session."""

    def __init__(self, session: AsyncSession, model: type) -> None:
        self._session = session
        self._model = model

    async def change(self, user_id: Any, values: dict[str, Any]) -> DateTimePreferences:
        async with SQLAlchemyUnitOfWork(self._session) as uow:
            current = await load_preferences(uow.session, self._model, user_id)
            # Checked as a whole before anything is written.
            changed = DateTimePreferences(**{**current.as_dict(), **values})
            if values:
                await SQLPreferences(uow.session, self._model).change(
                    user_id, {name: getattr(changed, name) for name in values}
                )
            await uow.commit()
        return changed


# -- the viewer's zone for one request ------------------------------------------------


def _is_locale(value: str) -> bool:
    return len(value) <= MAX_LOCALE_LENGTH and _LOCALE.fullmatch(value) is not None


def accept_language_locale(value: str | None) -> str | None:
    """The language tag an ``Accept-Language`` header prefers, or ``None``.

    The highest ``q`` wins, the first of equals; ``*``, ``q=0`` and anything
    that is no BCP 47 tag are passed over. A missing or over-long header is
    none: a client's header never fails a request.
    """

    if not value or len(value) > _MAX_ACCEPT_LANGUAGE:
        return None
    best: str | None = None
    best_q = 0.0
    for item in value.split(","):
        tag, _, params = item.partition(";")
        tag = tag.strip()
        q = 1.0
        for param in params.split(";") if params else ():
            name, _, number = param.partition("=")
            if name.strip().lower() == "q":
                try:
                    q = float(number.strip())
                except ValueError:
                    q = 0.0
        if not 0 < q <= 1 or not _is_locale(tag):
            continue
        if q > best_q:
            best, best_q = tag, q
    return best


def signup_locale(connection: HTTPConnection, named: str | None = None) -> str | None:
    """The locale a new account's Auto starts from: ``named`` (the sign-up's
    ``locale``), else the request's ``Accept-Language`` choice, else ``None``."""

    if named is not None and _is_locale(named):
        return named
    return accept_language_locale(connection.headers.get("accept-language"))


def header_time_zone(connection: HTTPConnection) -> str | None:
    """The canonical IANA zone ``X-Timezone`` names, or ``None``.

    A missing header, and one that names no IANA location (an offset such as
    ``+02:00``, ``localtime``, a path, anything over 64 characters), count as
    none: a client's header never fails a request.
    """

    value = connection.headers.get(TIME_ZONE_HEADER)
    if not value or len(value) > _MAX_HEADER_TIME_ZONE or not value.isascii():
        return None
    try:
        return canonical_timezone_name(value)
    except (InvalidTimezoneError, ValueError):
        return None


def request_time_zone(connection: HTTPConnection, preferences: DateTimePreferences | None = None) -> str:
    """The IANA zone a request's days are counted in.

    In order: the zone the account chose in Settings (``time_zone``; a choice
    beats whatever browser it signs in from), the browser's zone the request
    names in ``X-Timezone``, the browser's zone the account last reported
    (``detected_time_zone``), UTC. The header only stands in for Auto, so it
    is what counts without preferences (public routes, before sign-in).
    """

    if preferences is not None and preferences.time_zone:
        return preferences.time_zone
    header = header_time_zone(connection)
    if header is not None:
        return header
    if preferences is not None and preferences.detected_time_zone:
        return preferences.detected_time_zone
    return FALLBACK_TIME_ZONE


def request_today(
    connection: HTTPConnection,
    preferences: DateTimePreferences | None = None,
    *,
    now: datetime | None = None,
) -> date:
    """The viewer's calendar date: ``now`` (an aware instant, the current one
    by default) in :func:`request_time_zone`."""

    return today_in(request_time_zone(connection, preferences), now=now)


def preferred_time_zone(chosen: str | None, detected: str | None, default: str) -> str:
    """An account's Preferences zone, as its pages read it: the zone it chose
    in Preferences, else the one its browser reported (Auto), else
    ``default`` (the application's). A name this server cannot read is
    passed over. One rule for everything an account is told on its own clock
    without a request to name it: daily notices, quiet hours."""

    for name in (chosen, detected):
        if name:
            try:
                return canonical_timezone_name(name)
            except (InvalidTimezoneError, ValueError):
                continue
    return default


async def account_time_zone(db: AsyncSession, model: type, user_id: Any, default: str) -> str:
    """``user_id``'s :func:`preferred_time_zone` from the application's
    preferences class ``model``; ``default`` without a row."""

    row = (
        await db.execute(
            select(model.time_zone, model.detected_time_zone).where(model.user_id == user_id)
        )
    ).one_or_none()
    if row is None:
        return default
    return preferred_time_zone(row[0], row[1], default)


def today_in(time_zone: str, *, now: datetime | None = None) -> date:
    """The calendar date in ``time_zone`` (an IANA name, e.g. what
    :func:`create_request_time_zone_dependency` answers) at ``now``, an aware
    instant (the current one by default)."""

    instant = datetime.now(UTC) if now is None else now
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return instant.astimezone(iana_timezone(time_zone)).date()


def create_request_time_zone_dependency(cfg: PreferencesRouterConfig) -> Callable[..., Awaitable[str]]:
    """A route dependency answering :func:`request_time_zone` for the signed-in
    account (its preferences loaded on the request's session). It needs
    ``cfg.get_current_user``; a public route calls :func:`request_time_zone`
    with the request alone."""

    async def time_zone(
        request: Request,
        user: Any = Depends(cfg.get_current_user),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> str:
        return request_time_zone(request, await load_preferences(db, cfg.model, user.id))

    return time_zone


# -- routes -----------------------------------------------------------------------


# Named DateTime…: the notifications' PreferencesIn/PreferencesOut are in the
# same OpenAPI document, and two models of one name publish under module paths.
class DateTimePreferencesOut(StrictResponseModel):
    date_format: DateFormat
    clock: Clock
    week_start: WeekStart
    # null: the browser's.
    time_zone: str | None
    detected_time_zone: str | None
    detected_locale: str | None


class DateTimePreferencesIn(StrictRequestModel):
    """The fields to change; a field left out stays as it is."""

    date_format: DateFormat | None = None
    clock: Clock | None = None
    week_start: WeekStart | None = None
    time_zone: IanaTimezoneName | None = None
    detected_time_zone: IanaTimezoneName | None = None
    detected_locale: LocaleTag | None = None

    @field_validator("date_format", "clock", "week_start")
    @classmethod
    def _not_null(cls, value: str | None) -> str:
        # Only a field that was sent is checked: left out, it stays as it is;
        # sent as null, it is refused (only a zone or a report goes back to null).
        if value is None:
            raise ValueError("cannot be null; send auto")
        return value


class DateTimePreferencesMeOut(StrictResponseModel):
    preferences: DateTimePreferencesOut


def preferences_me_extra(
    model: type,
    inner: Callable[[Any, Any], Awaitable[dict[str, Any]]] | None = None,
) -> Callable[[Any, Any], Awaitable[dict[str, Any]]]:
    """An ``AuthConfig.me_extra_fn`` that adds ``preferences`` to
    ``/auth/me``, after ``inner``'s own fields (the workspaces, the avatar)."""

    async def me_extra(user: Any, db: AsyncSession) -> dict[str, Any]:
        result = dict(await inner(user, db)) if inner is not None else {}
        result["preferences"] = (await load_preferences(db, model, user.id)).as_dict()
        return result

    inner_model: type[BaseModel] | None = getattr(inner, "__inator_response_model__", None)
    setattr(me_extra, PREFERENCES_MODEL_ATTRIBUTE, model)
    me_extra.__inator_response_model__ = (  # type: ignore[attr-defined]
        create_model("DateTimePreferencesMeExtraOut", __base__=(inner_model, DateTimePreferencesMeOut))
        if inner_model is not None
        else DateTimePreferencesMeOut
    )
    return me_extra


@dataclass(frozen=True)
class PreferencesRouterConfig:
    """Glue between the preferences route and one application: its mapped
    class and its ``get_db`` / ``get_current_user`` dependencies."""

    model: type
    get_db: Callable[..., Any]
    get_current_user: Callable[..., Any]


def create_preferences_router(cfg: PreferencesRouterConfig) -> APIRouter:
    router = APIRouter(tags=["preferences"])

    @router.patch("/auth/preferences", response_model=DateTimePreferencesOut)
    async def change_preferences(
        payload: DateTimePreferencesIn,
        user: Any = Depends(cfg.get_current_user),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict[str, Any]:
        values = {name: getattr(payload, name) for name in payload.model_fields_set}
        changed = await PreferencesService(db, cfg.model).change(user.id, values)
        return changed.as_dict()

    return router


__all__ = [
    "CLOCKS",
    "DATE_FORMATS",
    "DateTimeFormatter",
    "DateTimePreferences",
    "DateTimePreferencesIn",
    "DateTimePreferencesOut",
    "FALLBACK_TIME_ZONE",
    "IntegerUserPreferencesMixin",
    "PREFERENCES_MODEL_ATTRIBUTE",
    "PreferencesRouterConfig",
    "PreferencesService",
    "SQLPreferences",
    "TIME_ZONE_HEADER",
    "UUIDv7UserPreferencesMixin",
    "WEEK_STARTS",
    "accept_language_locale",
    "account_time_zone",
    "create_preferences_router",
    "create_request_time_zone_dependency",
    "header_time_zone",
    "load_preferences",
    "preferences_me_extra",
    "preferred_time_zone",
    "request_time_zone",
    "request_today",
    "signup_locale",
    "today_in",
]
