"""Leases on the rows of a work queue: claimed with ``SKIP LOCKED``, held
under a token until an expiry, counted per attempt.

Applications hand-rolled this for outboxes and job tables (netrun's Telegram
outbox and scan jobs, fitness's Healthinator outbox, cheat's replay chunks),
and the copies had the same bugs: a row claimed for its last attempt whose
worker died was never claimed again and never marked failed, and a stale
``running`` row stayed running. :class:`LeaseQueue` is the shared shape:

- A row is *available* when its ``available_at`` has come and nobody holds
  it: no token, or a lease that expired. ``available_at`` NULL closes the
  row for good (delivered, or failed past retrying).
- :meth:`LeaseQueue.claim` takes up to ``limit`` available rows in one
  statement, ``FOR UPDATE SKIP LOCKED``, so concurrent workers never get the
  same row and never wait for each other. Each claim gets a fresh token, an
  expiry ``lease_seconds`` ahead and one more attempt. A lease that expired
  is claimed again like any available row: that is the reclaim of a worker
  that died. With ``max_attempts``, a row whose lease expired on its last
  attempt is closed instead, with ``last_error`` saying so and
  ``exhausted_values(now)`` (a status, a finish time) written with it.
- :meth:`LeaseQueue.complete`, :meth:`LeaseQueue.fail` and
  :meth:`LeaseQueue.extend` act only while the token still matches. They
  answer False when the lease was lost (expired and claimed by another
  worker); the caller must then drop its result. ``fail`` schedules the next
  attempt after ``backoff(attempts)`` seconds, or closes the row at the
  attempt cap or when told not to retry.

Every method runs on the caller's ``AsyncSession`` or ``AsyncConnection``
and never commits: commit the claim before doing the work, so the lease is
visible to other workers while it runs, and commit each outcome. Times come
from ``now`` (default: the current UTC time), so a test moves the clock by
passing it. The statements work on SQLite too (no ``SKIP LOCKED`` there;
one worker at a time).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from .ids import uuid7

type LeaseExecutor = AsyncSession | AsyncConnection

EXPIRED_ON_LAST_ATTEMPT = "lease expired during the last attempt"
"""``last_error`` of a row closed because its last lease expired."""


@dataclass(frozen=True, slots=True)
class LeaseColumns:
    """The queue table's column names; ``attempts`` and ``last_error`` are optional."""

    token: str = "lease_token"
    expires_at: str = "lease_expires_at"
    available_at: str = "available_at"
    attempts: str | None = "attempt_count"
    last_error: str | None = "last_error"


@dataclass(frozen=True, slots=True)
class Lease:
    """One claimed row: its primary key, the token that proves the claim,
    the lease expiry, the attempt this claim is (1 for the first), and the
    whole row as the claim left it."""

    id: Any
    token: Any
    expires_at: datetime
    attempts: int | None
    row: sa.Row[Any]


def exponential_backoff(
    base_seconds: float = 5.0, max_seconds: float = 3600.0
) -> Callable[[int], float]:
    """``base * 2 ** (attempts - 1)`` seconds, at most ``max_seconds``."""

    if not (math.isfinite(base_seconds) and base_seconds >= 0):
        raise ValueError("base_seconds must be a finite non-negative number")
    if not (math.isfinite(max_seconds) and max_seconds >= 0):
        raise ValueError("max_seconds must be a finite non-negative number")

    def delay(attempts: int) -> float:
        return min(max_seconds, base_seconds * 2.0 ** min(max(attempts - 1, 0), 64))

    return delay


def _positive_seconds(value: float, name: str) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite positive number of seconds")
    return float(value)


class LeaseQueue:
    """Leases on the rows of ``table`` (a ``Table`` or a mapped class)."""

    def __init__(
        self,
        table: Any,
        *,
        lease_seconds: float,
        columns: LeaseColumns = LeaseColumns(),
        max_attempts: int | None = None,
        backoff: Callable[[int], float] = exponential_backoff(),
        error_limit: int = 2000,
        exhausted_values: Callable[[datetime], Mapping[str, Any]] | None = None,
    ) -> None:
        self.table: sa.Table = getattr(table, "__table__", table)
        # Written with a row closed because its last attempt's lease ran
        # out (a status column, a finish time), as ``fail(values=)`` is.
        self.exhausted_values = exhausted_values
        primary_key = list(self.table.primary_key.columns)
        if len(primary_key) != 1:
            raise ValueError(f"{self.table.name} needs a single-column primary key")
        if max_attempts is not None and (
            isinstance(max_attempts, bool) or max_attempts < 1
        ):
            raise ValueError("max_attempts must be at least 1, or None")
        if max_attempts is not None and columns.attempts is None:
            raise ValueError("max_attempts needs an attempts column")
        self.lease_seconds = _positive_seconds(lease_seconds, "lease_seconds")
        self.max_attempts = max_attempts
        self.backoff = backoff
        self.error_limit = error_limit
        self._id = primary_key[0]
        self._token = self._column(columns.token)
        self._expires_at = self._column(columns.expires_at)
        self._available_at = self._column(columns.available_at)
        self._attempts = self._column(columns.attempts) if columns.attempts else None
        self._last_error = (
            self._column(columns.last_error) if columns.last_error else None
        )

    def _column(self, name: str) -> sa.Column[Any]:
        try:
            return self.table.c[name]
        except KeyError:
            raise ValueError(f"{self.table.name} has no column {name!r}") from None

    def _new_token(self) -> Any:
        token = uuid7()
        return token if isinstance(self._token.type, sa.Uuid) else str(token)

    def _error(self, error: str | None) -> dict[str, Any]:
        if self._last_error is None:
            return {}
        return {self._last_error.name: None if error is None else error[: self.error_limit]}

    def _free(self, now: datetime) -> sa.ColumnElement[bool]:
        return sa.or_(
            self._token.is_(None),
            self._expires_at.is_(None),
            self._expires_at <= now,
        )

    async def claim(
        self,
        executor: LeaseExecutor,
        *,
        limit: int = 1,
        where: Sequence[sa.ColumnElement[bool]] = (),
        order_by: Sequence[Any] | None = None,
        lease_seconds: float | None = None,
        now: datetime | None = None,
    ) -> list[Lease]:
        """Claim up to ``limit`` available rows matching ``where``.

        Rows go in ``order_by`` order (default: ``available_at``, then the
        primary key); the leases come back in primary-key order. All rows of
        one call share a token. ``lease_seconds`` overrides the queue's lease
        length for this claim. The token is a UUIDv7: a ``uuid.UUID`` for a
        ``Uuid`` column, its text for any other.
        """

        if isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be at least 1")
        now = now or datetime.now(UTC)
        expires_at = now + timedelta(
            seconds=_positive_seconds(self.lease_seconds if lease_seconds is None else lease_seconds, "lease_seconds")
        )
        available = [
            self._available_at.is_not(None),
            self._available_at <= now,
            self._free(now),
            *where,
        ]
        if self.max_attempts is not None:
            assert self._attempts is not None
            await self._close_exhausted(executor, available, now)
            # A row the close skipped while another transaction held it may
            # be free by now; it still must not get an attempt past the cap.
            available.append(
                sa.func.coalesce(self._attempts, 0) < self.max_attempts
            )
        picked = (
            sa.select(self._id)
            .where(*available)
            .order_by(*(order_by or (self._available_at, self._id)))
            .limit(limit)
            .with_for_update(skip_locked=True)
            .cte("lease_picked")
            .prefix_with("MATERIALIZED", dialect="postgresql")
        )
        token = self._new_token()
        values: dict[str, Any] = {
            self._token.name: token,
            self._expires_at.name: expires_at,
        }
        if self._attempts is not None:
            values[self._attempts.name] = sa.func.coalesce(self._attempts, 0) + 1
        result = await executor.execute(
            sa.update(self.table)
            .where(self._id.in_(sa.select(picked.c[self._id.name])))
            .values(values)
            .returning(*self.table.c)
        )
        rows = sorted(result.all(), key=lambda row: row._mapping[self._id.name])
        return [
            Lease(
                id=row._mapping[self._id.name],
                token=token,
                expires_at=expires_at,
                attempts=(
                    None if self._attempts is None else row._mapping[self._attempts.name]
                ),
                row=row,
            )
            for row in rows
        ]

    async def _close_exhausted(
        self,
        executor: LeaseExecutor,
        available: list[sa.ColumnElement[bool]],
        now: datetime,
    ) -> None:
        # A row that is available again with no attempt left was claimed for
        # its last attempt and the lease ran out: the worker died. Close it,
        # or it would be offered forever and never reported.
        assert self._attempts is not None and self.max_attempts is not None
        exhausted = (
            sa.select(self._id)
            .where(*available, self._attempts >= self.max_attempts)
            .with_for_update(skip_locked=True)
        )
        await executor.execute(
            sa.update(self.table)
            .where(self._id.in_(exhausted))
            .values(
                {
                    self._token.name: None,
                    self._expires_at.name: None,
                    self._available_at.name: None,
                    **self._error(EXPIRED_ON_LAST_ATTEMPT),
                    **dict(self.exhausted_values(now) if self.exhausted_values else {}),
                }
            )
        )

    def _held(self, lease: Lease) -> sa.ColumnElement[bool]:
        return sa.and_(self._id == lease.id, self._token == lease.token)

    async def _finish(self, executor: LeaseExecutor, lease: Lease, values: dict[str, Any]) -> bool:
        result = await executor.execute(
            sa.update(self.table).where(self._held(lease)).values(values)
        )
        return result.rowcount == 1

    async def complete(
        self,
        executor: LeaseExecutor,
        lease: Lease,
        *,
        values: Mapping[str, Any] | None = None,
        delete: bool = False,
    ) -> bool:
        """Finish the work: release the row and close it (``available_at``
        NULL), or delete it. ``values`` are written with it and may reopen the
        row, e.g. ``{"available_at": next_run}`` for a recurring job; a
        reopened row starts over at attempt 1 on its next claim (a closed row
        keeps its count). False when the lease was lost; nothing is written
        then."""

        if delete:
            result = await executor.execute(sa.delete(self.table).where(self._held(lease)))
            return result.rowcount == 1
        update: dict[str, Any] = {
            self._token.name: None,
            self._expires_at.name: None,
            self._available_at.name: None,
            **self._error(None),
        }
        values = dict(values or {})
        if self._attempts is not None and values.get(self._available_at.name) is not None:
            # Attempts count failures of one run; successful runs of a
            # recurring job must not use up its max_attempts or its backoff.
            update[self._attempts.name] = 0
        return await self._finish(executor, lease, {**update, **values})

    async def fail(
        self,
        executor: LeaseExecutor,
        lease: Lease,
        *,
        error: str | None = None,
        retry: bool = True,
        retry_after: float | None = None,
        count_attempt: bool = True,
        values: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Release the row after a failed attempt, recording ``error``.

        The row is offered again after ``retry_after`` seconds, by default
        ``backoff(attempts)``. It is closed instead (``available_at`` NULL)
        with ``retry=False`` (a permanent error) or when this was attempt
        ``max_attempts``. ``count_attempt=False`` gives the attempt back, for
        a delay that was not the row's fault (a rate limit's Retry-After).
        False when the lease was lost; nothing is written then.
        """

        now = now or datetime.now(UTC)
        attempts = lease.attempts or 0
        if not count_attempt:
            attempts = max(attempts - 1, 0)
        exhausted = self.max_attempts is not None and attempts >= self.max_attempts
        if not retry or exhausted:
            available_at = None
        else:
            delay = self.backoff(attempts) if retry_after is None else retry_after
            if not (math.isfinite(delay) and delay >= 0):
                raise ValueError("the retry delay must be a finite non-negative number")
            available_at = now + timedelta(seconds=delay)
        update: dict[str, Any] = {
            self._token.name: None,
            self._expires_at.name: None,
            self._available_at.name: available_at,
            **self._error(error),
        }
        if self._attempts is not None and not count_attempt:
            update[self._attempts.name] = attempts
        return await self._finish(executor, lease, {**update, **dict(values or {})})

    async def extend(
        self,
        executor: LeaseExecutor,
        lease: Lease,
        *,
        lease_seconds: float | None = None,
        now: datetime | None = None,
    ) -> Lease | None:
        """Push the expiry ``lease_seconds`` ahead of ``now`` for long work;
        the extended lease, or None when it was lost."""

        now = now or datetime.now(UTC)
        expires_at = now + timedelta(
            seconds=_positive_seconds(self.lease_seconds if lease_seconds is None else lease_seconds, "lease_seconds")
        )
        held = await self._finish(executor, lease, {self._expires_at.name: expires_at})
        if not held:
            return None
        return Lease(
            id=lease.id,
            token=lease.token,
            expires_at=expires_at,
            attempts=lease.attempts,
            row=lease.row,
        )


__all__ = [
    "EXPIRED_ON_LAST_ATTEMPT",
    "Lease",
    "LeaseColumns",
    "LeaseExecutor",
    "LeaseQueue",
    "exponential_backoff",
]
