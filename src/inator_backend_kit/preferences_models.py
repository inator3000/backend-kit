"""The date and time preferences table, without the HTTP side.

The mixins an application's ``UserPreferences`` model is built on, and the
choices its CHECK constraints allow. Nothing here loads FastAPI, so an
application layer that imports its ORM models stays transport-free;
:mod:`inator_backend_kit.preferences` (the router, ``preferences_me_extra``,
the formatter) exports the same names.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, ClassVar
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, String
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from .models import integer_foreign_key, timestamp_now, uuid7_foreign_key

DATE_FORMATS: tuple[str, ...] = ("auto", "named", "dotted", "iso")
CLOCKS: tuple[str, ...] = ("auto", "24h", "12h")
WEEK_STARTS: tuple[str, ...] = ("auto", "mon", "sun", "sat")
MAX_LOCALE_LENGTH = 35


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


class _UserPreferencesFieldsMixin:
    date_format: Mapped[str] = mapped_column(
        String(8), nullable=False, default="auto", server_default="auto"
    )
    clock: Mapped[str] = mapped_column(
        String(4), nullable=False, default="auto", server_default="auto"
    )
    week_start: Mapped[str] = mapped_column(
        String(4), nullable=False, default="auto", server_default="auto"
    )
    # NULL: the browser's (Auto).
    time_zone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # What the browser last reported, for Auto.
    detected_time_zone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detected_locale: Mapped[str | None] = mapped_column(
        String(MAX_LOCALE_LENGTH), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=timestamp_now()
    )

    @declared_attr.directive
    def __table_args__(cls) -> tuple[Any, ...]:
        name = cls.__tablename__
        return (
            CheckConstraint(
                _in("date_format", DATE_FORMATS), name=f"ck_{name}_date_format"
            ),
            CheckConstraint(_in("clock", CLOCKS), name=f"ck_{name}_clock"),
            CheckConstraint(
                _in("week_start", WEEK_STARTS), name=f"ck_{name}_week_start"
            ),
        )


class UUIDv7UserPreferencesMixin(_UserPreferencesFieldsMixin):
    """The preferences of a UUIDv7-ID user: one row per account, gone with it."""

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def user_id(cls) -> Mapped[UUID]:
        return uuid7_foreign_key(
            f"{cls.__user_table__}.id", ondelete="CASCADE", primary_key=True
        )


class IntegerUserPreferencesMixin(_UserPreferencesFieldsMixin):
    """The preferences of an integer-ID user: one row per account, gone with it."""

    __user_table__: ClassVar[str] = "users"

    @declared_attr
    def user_id(cls) -> Mapped[int]:
        return integer_foreign_key(
            f"{cls.__user_table__}.id", ondelete="CASCADE", primary_key=True
        )


__all__ = [
    "CLOCKS",
    "DATE_FORMATS",
    "MAX_LOCALE_LENGTH",
    "WEEK_STARTS",
    "IntegerUserPreferencesMixin",
    "UUIDv7UserPreferencesMixin",
]
