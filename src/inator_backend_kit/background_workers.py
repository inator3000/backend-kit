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
    ``stop_timeout_seconds`` bounds :meth:`stop`: a worker that ignores its
    cancellation is logged by name and left behind, so the shutdown steps
    after ``stop()`` (disposing the database pool, say) still run.  The event
    loop's own teardown cancels the worker again and waits for it without a
    bound, so the process exits only once the worker honours a cancellation.
    ``clock`` and ``sleep`` are for tests.
    """

    def __init__(
        self,
        *,
        restart_delay_seconds: float = 1.0,
        max_restart_delay_seconds: float = 60.0,
        healthy_after_seconds: float | None = None,
        stop_timeout_seconds: float = 10.0,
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
        if not stop_timeout_seconds > 0:
            raise ValueError("stop_timeout_seconds must be positive")
        self._stop_timeout_seconds = stop_timeout_seconds
        self._restart_delay_seconds = restart_delay_seconds
        self._max_restart_delay_seconds = max_restart_delay_seconds
        self._healthy_after_seconds = healthy
        self._logger = logger or _logger
        self._clock = clock
        self._sleep = sleep
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # Workers a timed-out stop() left running: a start() before they end
        # would run a second copy of the same job beside them.
        self._abandoned: dict[str, asyncio.Task[None]] = {}
        self._waiting: set[str] = set()

    async def start(self, workers: Mapping[str, BackgroundWorker]) -> None:
        """Start one supervised task per worker; refused while already running.

        Also refused while a worker an earlier :meth:`stop` gave up on is
        still running: starting it again would run two copies at once.
        Async so it can be a startup handler as it is.
        """

        if self._tasks:
            raise RuntimeError("Background workers are already running")
        self._abandoned = {
            name: task for name, task in self._abandoned.items() if not task.done()
        }
        if self._abandoned:
            raise RuntimeError(
                "Background workers a stop() gave up on are still running: "
                + ", ".join(sorted(self._abandoned))
            )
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
        """Cancel every worker and wait for them; harmless when not running.

        Waits at most ``stop_timeout_seconds``; the workers still running then
        are logged by name and abandoned.
        """

        tasks = dict(self._tasks)
        self._tasks.clear()
        for task in tasks.values():
            task.cancel()
        if tasks:
            _done, pending = await asyncio.wait(
                tasks.values(), timeout=self._stop_timeout_seconds
            )
            if pending:
                self._abandoned.update(
                    (name, task) for name, task in tasks.items() if task in pending
                )
                self._logger.error(
                    "Background workers ignored cancellation for %.1fs: %s",
                    self._stop_timeout_seconds,
                    ", ".join(sorted(n for n, t in tasks.items() if t in pending)),
                )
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
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                # stop() cancelled a worker that swallowed the cancellation
                # and ended later: it is stopped, not restarted.
                return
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


PERIODIC_JOB_NOT_STARTED = "periodic_job_not_started"
"""The readiness code while a job that gates readiness has not succeeded once."""
PERIODIC_JOB_STALE = "periodic_job_stale"
"""The readiness code when a job's last success is older than ``stale_after_seconds``."""


class PeriodicJob:
    """Run ``run_once`` every ``interval_seconds``, for :class:`SupervisedWorkers`.

    ``workers.start({job.name: job})``: a run that raises is logged and the
    next one comes after the interval, so a failing job neither stops nor
    restarts in a tight loop. ``initial_delay_seconds`` defers the first run.
    With ``ready_after_first_run``, :meth:`readiness_check` reports the
    instance not ready until one run succeeded, for a job whose first result
    the application needs (a cache it fills, a reconciliation). With
    ``stale_after_seconds`` it also reports not ready once no run has
    succeeded for that long (counted from the job's start before the first
    success), for a job that must keep succeeding.

    ``drain_on_stop`` lets a run in flight finish when the job is stopped
    (``SupervisedWorkers.stop`` cancels it): the run is shielded, the job
    stops once it returns. For a run that must not stop halfway, such as one
    that changes files and records that in the database.
    ``SupervisedWorkers``' ``stop_timeout_seconds`` is the hard bound: past
    it, ``stop`` logs the job and returns, and the event loop's teardown
    cancels every task left, the run included. Size it for the longest run.
    """

    def __init__(
        self,
        name: str,
        run_once: Callable[[], Awaitable[None]],
        interval_seconds: float,
        *,
        initial_delay_seconds: float = 0.0,
        ready_after_first_run: bool = False,
        stale_after_seconds: float | None = None,
        drain_on_stop: bool = False,
        logger: logging.Logger | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(name, str) or _WORKER_NAME.fullmatch(name) is None:
            raise ValueError(f"Periodic job name {name!r} is not a valid worker name")
        if not interval_seconds > 0:
            raise ValueError("interval_seconds must be positive")
        if not initial_delay_seconds >= 0:
            raise ValueError("initial_delay_seconds must not be negative")
        if stale_after_seconds is not None and not stale_after_seconds > 0:
            raise ValueError("stale_after_seconds must be positive")
        self.name = name
        self._run_once = run_once
        self._interval_seconds = interval_seconds
        self._initial_delay_seconds = initial_delay_seconds
        self._ready_after_first_run = ready_after_first_run
        self._stale_after_seconds = stale_after_seconds
        self._drain_on_stop = drain_on_stop
        self._logger = logger or _logger
        self._sleep = sleep
        self._clock = clock
        self._succeeded = False
        # The last success, or the start before the first one.
        self._fresh_since: float | None = None

    async def __call__(self) -> None:
        self._fresh_since = self._clock()
        if self._initial_delay_seconds:
            await self._sleep(self._initial_delay_seconds)
        while True:
            try:
                await self._run()
            except Exception:
                self._logger.exception("Periodic job %s failed", self.name)
            else:
                self._succeeded = True
                self._fresh_since = self._clock()
            await self._sleep(self._interval_seconds)

    async def _run(self) -> None:
        if not self._drain_on_stop:
            await self._run_once()
            return
        run = asyncio.ensure_future(self._run_once())
        cancelled = False
        while True:
            try:
                await asyncio.shield(run)
            except asyncio.CancelledError:
                if run.done():
                    raise
                cancelled = True
                continue
            except Exception:
                if cancelled:
                    self._logger.exception("Periodic job %s failed", self.name)
                    raise asyncio.CancelledError from None
                raise
            break
        if cancelled:
            raise asyncio.CancelledError

    async def readiness_check(self, _db: object = None) -> NotReady | None:
        """A ``readiness_checks=`` entry.

        Not ready before the first success with ``ready_after_first_run``,
        and once the last success is older than ``stale_after_seconds``;
        otherwise ready.
        """

        if self._ready_after_first_run and not self._succeeded:
            return NotReady(f"{PERIODIC_JOB_NOT_STARTED}: {self.name}")
        if (
            self._stale_after_seconds is not None
            and self._fresh_since is not None
            and self._clock() - self._fresh_since > self._stale_after_seconds
        ):
            return NotReady(f"{PERIODIC_JOB_STALE}: {self.name}")
        return None


__all__ = [
    "BACKGROUND_WORKER_DOWN",
    "BackgroundWorker",
    "PERIODIC_JOB_NOT_STARTED",
    "PERIODIC_JOB_STALE",
    "PeriodicJob",
    "SupervisedWorkers",
]
