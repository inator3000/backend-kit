"""Supervised long-lived background workers for one application process.

An application that runs a feed reader, a delivery loop or a scheduler next to
its HTTP routes usually starts it with a bare ``asyncio.create_task``.  When
that coroutine raises, the task ends, the exception is logged at most once
when the task is garbage collected, and ``/api/ready`` stays green while the
work silently stopped.

:class:`SupervisedWorkers` owns those tasks instead.  A worker that raises or
returns is logged and started again after a delay that doubles up to a cap;
the delay starts over once a run lasted long enough to count as healthy.
While a worker waits for its restart, :meth:`SupervisedWorkers.readiness_check`
reports it, so the instance is not ready until every worker runs again.

Workers are process-local: with several replicas each one runs its own, so a
worker that must run once per deployment needs its own claim or lease.
This module has no transport dependency.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping

from .readiness import NotReady

type BackgroundWorker = Callable[[], Awaitable[None]]
"""A long-lived coroutine factory; it is called again for every restart."""

BACKGROUND_WORKER_DOWN = "background_worker_down"
"""The stable code that starts the readiness reason."""

# The names end up in the public readiness reason, joined by ", ".
_WORKER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

_logger = logging.getLogger(__name__)


class SupervisedWorkers:
    """Run named workers, restart the ones that stop, report the ones that are down.

    ``restart_delay_seconds`` is the first delay after a worker stops; each
    stop in a row doubles it up to ``max_restart_delay_seconds``.  A run that
    lasted ``healthy_after_seconds`` (default: the maximum delay) resets it.
    ``clock`` and ``sleep`` are for tests.
    """

    def __init__(
        self,
        *,
        restart_delay_seconds: float = 1.0,
        max_restart_delay_seconds: float = 60.0,
        healthy_after_seconds: float | None = None,
        logger: logging.Logger | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not restart_delay_seconds > 0:
            raise ValueError("restart_delay_seconds must be positive")
        if not max_restart_delay_seconds >= restart_delay_seconds:
            raise ValueError(
                "max_restart_delay_seconds must be at least restart_delay_seconds"
            )
        healthy = (
            max_restart_delay_seconds
            if healthy_after_seconds is None
            else healthy_after_seconds
        )
        if not healthy >= 0:
            raise ValueError("healthy_after_seconds must not be negative")
        self._restart_delay_seconds = restart_delay_seconds
        self._max_restart_delay_seconds = max_restart_delay_seconds
        self._healthy_after_seconds = healthy
        self._logger = logger or _logger
        self._clock = clock
        self._sleep = sleep
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._waiting: set[str] = set()

    async def start(self, workers: Mapping[str, BackgroundWorker]) -> None:
        """Start one supervised task per worker; refused while already running.

        Async so it can be a startup handler as it is.
        """

        if self._tasks:
            raise RuntimeError("Background workers are already running")
        for name in workers:
            if not isinstance(name, str) or _WORKER_NAME.fullmatch(name) is None:
                raise ValueError(
                    f"Background worker name {name!r} must be 1-64 letters, digits, "
                    "'_', '.' or '-', starting with a letter or digit"
                )
        self._tasks = {
            name: asyncio.create_task(self._supervise(name, worker), name=name)
            for name, worker in workers.items()
        }

    async def stop(self) -> None:
        """Cancel every worker and wait for them; harmless when not running."""

        tasks = tuple(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._waiting.clear()

    @property
    def down(self) -> tuple[str, ...]:
        """The workers that are not running now, sorted by name."""

        stopped = {name for name, task in self._tasks.items() if task.done()}
        return tuple(sorted(self._waiting | stopped))

    async def readiness_check(self, _db: object = None) -> NotReady | None:
        """A ``readiness_checks=`` entry: not ready while any worker is down."""

        down = self.down
        if down:
            return NotReady(f"{BACKGROUND_WORKER_DOWN}: {', '.join(down)}")
        return None

    async def _supervise(self, name: str, worker: BackgroundWorker) -> None:
        delay = self._restart_delay_seconds
        while True:
            started = self._clock()
            try:
                await worker()
            except asyncio.CancelledError:
                # Only stop() ends a worker for good. A CancelledError while
                # nobody cancels this task came from something the worker
                # awaited (a library's inner task): a failure like any other.
                task = asyncio.current_task()
                if task is None or task.cancelling():
                    raise
                self._logger.exception("Background worker %s failed", name)
            except Exception:
                self._logger.exception("Background worker %s failed", name)
            else:
                self._logger.error("Background worker %s returned", name)
            if self._clock() - started >= self._healthy_after_seconds:
                delay = self._restart_delay_seconds
            self._logger.warning(
                "Restarting background worker %s in %.1fs", name, delay
            )
            self._waiting.add(name)
            try:
                await self._sleep(delay)
            finally:
                self._waiting.discard(name)
            delay = min(delay * 2, self._max_restart_delay_seconds)


__all__ = ["BACKGROUND_WORKER_DOWN", "BackgroundWorker", "SupervisedWorkers"]
