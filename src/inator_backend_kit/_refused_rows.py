"""Keep what people wrote out of the log when the database refuses a row.

``hide_parameters`` hides a statement's values, but PostgreSQL adds the row
itself: ``DETAIL: Failing row contains (...)``, ``Key (email)=(...) already
exists``. An error nobody handled is logged with its traceback, and that text
stands in every exception of the chain. The message, the constraint, the
column and the SQLSTATE stay: they say what went wrong.
"""

from __future__ import annotations

import re

from sqlalchemy import event
from sqlalchemy.engine import Engine, ExceptionContext

_DETAIL = re.compile(r"\n?DETAIL:.*?(?=\nHINT:|\nCONTEXT:|\Z)", re.DOTALL)


def hide_refused_rows(engine: Engine) -> None:
    """Drop PostgreSQL's ``DETAIL`` from every error ``engine`` raises."""

    event.listen(engine, "handle_error", _drop_detail)


def _drop_detail(context: ExceptionContext) -> None:
    pending: list[BaseException | None] = [
        context.sqlalchemy_exception,
        context.original_exception,
    ]
    seen: set[int] = set()
    while pending:
        error = pending.pop()
        if error is None or id(error) in seen:
            continue
        seen.add(id(error))
        error.args = tuple(
            _DETAIL.sub("", part) if isinstance(part, str) else part
            for part in error.args
        )
        # asyncpg keeps the detail beside the message and prints both.
        if hasattr(error, "sqlstate") and getattr(error, "detail", None):
            setattr(error, "detail", None)
        pending += [error.__cause__, error.__context__]
