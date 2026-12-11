"""``SupervisedWorkers``: long-lived tasks that come back after they fail.

Every test drives the supervisor through its public API with a sleep it can
hold and release, so a restart happens exactly when the test says.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from inator_backend_kit import NotReady, PeriodicJob, SupervisedWorkers


class GatedSleep:
    """Stands in for ``asyncio.sleep``: records each delay and waits for a release."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self._release = asyncio.Event()
        self.waiting = asyncio.Event()

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)
        self.waiting.set()
        await self._release.wait()
        self._release.clear()

    async def release(self) -> None:
        """Let one waiting restart through, then let the restarted worker run."""
        self.waiting.clear()
        self._release.set()
        for _ in range(5):
            await asyncio.sleep(0)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def block_forever(started: list[str], stopped: set[str], name: str) -> None:
    started.append(name)
    try:
        await asyncio.Event().wait()
    finally:
        stopped.add(name)


def reason(result: NotReady | None) -> str | None:
    return None if result is None else result.reason


@pytest.mark.asyncio
async def test_every_worker_runs_until_stop_and_the_instance_is_ready() -> None:
    started: list[str] = []
    stopped: set[str] = set()
    restarts: list[float] = []

    async def no_restart(seconds: float) -> None:
        # A restart here means stop() did not end the worker; raising ends the
        # supervisor so the test fails by name instead of hanging in stop().
        restarts.append(seconds)
        raise RuntimeError("a worker was restarted after stop()")

    workers = SupervisedWorkers(sleep=no_restart)

    await workers.start(
        {
            "feed": lambda: block_forever(started, stopped, "feed"),
            "mailer": lambda: block_forever(started, stopped, "mailer"),
        }
    )
    await settle()
    try:
        assert sorted(started) == ["feed", "mailer"]
        assert await workers.readiness_check(None) is None
        assert workers.down == ()
        with pytest.raises(RuntimeError, match="already running"):
            await workers.start({"other": lambda: block_forever(started, stopped, "x")})
    finally:
        await asyncio.wait_for(workers.stop(), timeout=5)

    assert stopped == {"feed", "mailer"}
    assert restarts == []
    # Stopping twice is harmless, and a stopped supervisor can start again.
    await asyncio.wait_for(workers.stop(), timeout=5)
    await workers.start({"feed": lambda: block_forever(started, stopped, "feed")})
    await settle()
    await asyncio.wait_for(workers.stop(), timeout=5)
    assert started.count("feed") == 2
    assert restarts == []


@pytest.mark.asyncio
async def test_a_failed_worker_is_logged_reported_and_restarted_with_backoff(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sleep = GatedSleep()
    started: list[str] = []
    stopped: set[str] = set()
    attempts = 0

    async def flaky() -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 3:
            raise OSError("scanner crashed")
        await block_forever(started, stopped, "scanner")

    workers = SupervisedWorkers(
        restart_delay_seconds=1.0,
        max_restart_delay_seconds=3.0,
        sleep=sleep,
    )
    caplog.set_level(logging.WARNING, logger="inator_backend_kit.background_workers")
    await workers.start(
        {
            "scanner": flaky,
            "feed": lambda: block_forever(started, stopped, "feed"),
        }
    )
    try:
        await settle()
        assert "scanner crashed" in caplog.text
        assert reason(await workers.readiness_check(None)) == (
            "background_worker_down: scanner"
        )
        assert workers.down == ("scanner",)

        await sleep.release()
        assert reason(await workers.readiness_check(None)) is not None
        await sleep.release()
        assert reason(await workers.readiness_check(None)) is not None
        await sleep.release()

        assert attempts == 4
        assert "scanner" in started
        # Doubling, capped at the maximum.
        assert sleep.delays == [1.0, 2.0, 3.0]
        assert await workers.readiness_check(None) is None
        assert workers.down == ()
    finally:
        await asyncio.wait_for(workers.stop(), timeout=5)


@pytest.mark.asyncio
async def test_a_worker_that_returns_is_restarted_like_one_that_failed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sleep = GatedSleep()
    runs = 0

    async def returns_once() -> None:
        nonlocal runs
        runs += 1
        if runs > 1:
            await asyncio.Event().wait()

    workers = SupervisedWorkers(sleep=sleep)
    caplog.set_level(logging.WARNING, logger="inator_backend_kit.background_workers")
    await workers.start({"poller": returns_once})
    try:
        await settle()
        assert workers.down == ("poller",)
        assert "poller returned" in caplog.text

        await sleep.release()
        assert runs == 2
        assert workers.down == ()
    finally:
        await asyncio.wait_for(workers.stop(), timeout=5)


@pytest.mark.asyncio
async def test_the_backoff_starts_over_after_a_healthy_run() -> None:
    sleep = GatedSleep()
    clock = Clock()
    runs = 0
    healthy_run = asyncio.Event()

    async def worker() -> None:
        nonlocal runs
        runs += 1
        if runs == 3:
            # Ran long enough to count as healthy before it failed.
            await healthy_run.wait()
            clock.now += 30.0
        if runs >= 5:
            await asyncio.Event().wait()
        raise RuntimeError("lost the upstream")

    workers = SupervisedWorkers(
        restart_delay_seconds=1.0,
        max_restart_delay_seconds=16.0,
        healthy_after_seconds=30.0,
        clock=clock,
        sleep=sleep,
    )
    await workers.start({"feed": worker})
    try:
        await settle()
        await sleep.release()  # after run 1 (1 s)
        await sleep.release()  # after run 2 (2 s); run 3 is now running
        assert workers.down == ()
        healthy_run.set()
        await settle()
        await sleep.release()  # after the healthy run 3
        await sleep.release()  # after run 4

        assert runs == 5
        assert sleep.delays == [1.0, 2.0, 1.0, 2.0]
    finally:
        await asyncio.wait_for(workers.stop(), timeout=5)


@pytest.mark.asyncio
async def test_every_down_worker_is_named_in_the_reason() -> None:
    sleep = GatedSleep()

    async def broken() -> None:
        raise RuntimeError("no")

    workers = SupervisedWorkers(sleep=sleep)
    await workers.start({"telegram": broken, "feed": broken})
    try:
        await settle()
        assert reason(await workers.readiness_check(None)) == (
            "background_worker_down: feed, telegram"
        )
    finally:
        await asyncio.wait_for(workers.stop(), timeout=5)
    # Stopped workers are not down: there is nothing left to report.
    assert await workers.readiness_check(None) is None


@pytest.mark.asyncio
async def test_stop_ends_a_worker_waiting_to_restart() -> None:
    sleep = GatedSleep()

    async def broken() -> None:
        raise RuntimeError("no")

    workers = SupervisedWorkers(sleep=sleep)
    await workers.start({"feed": broken})
    await asyncio.wait_for(sleep.waiting.wait(), timeout=5)

    await asyncio.wait_for(workers.stop(), timeout=5)

    assert workers.down == ()
    assert await workers.readiness_check(None) is None


@pytest.mark.asyncio
async def test_a_name_unfit_for_the_public_reason_is_refused() -> None:
    workers = SupervisedWorkers()

    async def idle() -> None:
        await asyncio.Event().wait()

    for name in ("", " feed", "feed,mail"):
        with pytest.raises(ValueError, match="worker name"):
            await workers.start({name: idle})
    assert workers.down == ()


@pytest.mark.parametrize(
    "options",
    [
        {"restart_delay_seconds": 0},
        {"restart_delay_seconds": 5.0, "max_restart_delay_seconds": 1.0},
        {"healthy_after_seconds": -1.0},
    ],
)
def test_delays_that_cannot_back_off_are_refused(options: dict) -> None:
    with pytest.raises(ValueError):
        SupervisedWorkers(**options)


@pytest.mark.asyncio
async def test_a_worker_cancelled_by_someone_else_is_restarted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Only stop() ends a worker for good.

    A worker that awaits a future another owner cancels (a library's inner
    task) gets ``CancelledError`` though nobody cancelled the supervisor.
    """
    sleep = GatedSleep()
    runs = 0

    async def awaits_a_cancelled_future() -> None:
        nonlocal runs
        runs += 1
        if runs > 1:
            await asyncio.Event().wait()
        future = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_soon(future.cancel)
        await future

    workers = SupervisedWorkers(sleep=sleep)
    caplog.set_level(logging.WARNING, logger="inator_backend_kit.background_workers")
    await workers.start({"feed": awaits_a_cancelled_future})
    try:
        await asyncio.wait_for(sleep.waiting.wait(), timeout=5)
        assert workers.down == ("feed",)
        assert "Background worker feed failed" in caplog.text

        await sleep.release()
        assert runs == 2
        assert workers.down == ()
    finally:
        await asyncio.wait_for(workers.stop(), timeout=5)
    assert workers.down == ()


@pytest.mark.asyncio
async def test_stop_gives_up_on_a_worker_that_ignores_cancellation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A worker that swallows CancelledError used to hang stop(), and with it
    # the application's shutdown, until the container was killed.
    release = asyncio.Event()

    async def stubborn() -> None:
        while not release.is_set():
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                continue

    async def polite() -> None:
        await asyncio.Event().wait()

    workers = SupervisedWorkers(stop_timeout_seconds=0.05)
    await workers.start({"stubborn": stubborn, "polite": polite})
    await settle()

    with caplog.at_level(logging.ERROR):
        await asyncio.wait_for(workers.stop(), timeout=5)

    assert any(
        "stubborn" in record.getMessage() and "polite" not in record.getMessage()
        for record in caplog.records
    )
    release.set()
    await settle()
    # Once it finally ends, the stopped worker is not started again.
    assert not any("Restarting" in r.getMessage() for r in caplog.records)


def test_a_stop_timeout_must_be_positive() -> None:
    with pytest.raises(ValueError, match="stop_timeout_seconds"):
        SupervisedWorkers(stop_timeout_seconds=0)


_SHUTDOWN_SCRIPT = """
import asyncio
import logging
import time

from inator_backend_kit import SupervisedWorkers

logging.basicConfig(level=logging.ERROR, format="%(message)s")


async def slow_to_stop():
    try:
        await asyncio.sleep(3600)
    except asyncio.CancelledError:
        # Swallows the first cancellation, then honours the next one.
        await asyncio.sleep(3600)


async def main():
    workers = SupervisedWorkers(stop_timeout_seconds=0.2)
    await workers.start({"slow-to-stop": slow_to_stop})
    await asyncio.sleep(0.05)
    started = time.monotonic()
    await workers.stop()
    print(f"AFTER-STOP {time.monotonic() - started:.2f}", flush=True)


asyncio.run(main())
"""


def test_after_a_bounded_stop_the_next_shutdown_steps_run_and_the_process_exits(
    tmp_path,
) -> None:
    # What stop_timeout_seconds promises at process level: stop() returns,
    # the application's later shutdown steps run, and asyncio's teardown
    # ends a worker that honours its second cancellation.
    import subprocess
    import sys

    script = tmp_path / "shutdown.py"
    script.write_text(_SHUTDOWN_SCRIPT)
    finished = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert finished.returncode == 0, finished.stderr
    stop_seconds = float(finished.stdout.split("AFTER-STOP ")[1])
    assert stop_seconds < 2
    assert "slow-to-stop" in finished.stderr
@pytest.mark.asyncio
async def test_a_periodic_job_survives_failures_and_gates_readiness_on_a_success(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Six applications wrote this loop by hand; dash's had no readiness and
    # stopped for good on its first exception.
    sleep = GatedSleep()
    outcomes = [RuntimeError("upstream down"), None]
    runs: list[str] = []

    async def reconcile() -> None:
        runs.append("run")
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome

    job = PeriodicJob(
        "reconcile",
        reconcile,
        interval_seconds=30,
        ready_after_first_run=True,
        sleep=sleep,
    )
    workers = SupervisedWorkers(sleep=sleep)
    with caplog.at_level(logging.ERROR):
        await workers.start({job.name: job})
        await asyncio.wait_for(sleep.waiting.wait(), timeout=5)

        assert runs == ["run"]
        assert sleep.delays == [30]
        assert reason(await job.readiness_check()) == "periodic_job_not_started: reconcile"
        assert "Periodic job reconcile failed" in caplog.text
        assert workers.down == ()

        await sleep.release()
        await asyncio.wait_for(sleep.waiting.wait(), timeout=5)

    assert runs == ["run", "run"]
    assert await job.readiness_check() is None
    await asyncio.wait_for(workers.stop(), timeout=5)


@pytest.mark.asyncio
async def test_a_periodic_job_waits_its_initial_delay() -> None:
    sleep = GatedSleep()
    runs: list[str] = []

    async def tick() -> None:
        runs.append("tick")

    job = PeriodicJob("tick", tick, interval_seconds=5, initial_delay_seconds=2, sleep=sleep)
    task = asyncio.create_task(job())
    await asyncio.wait_for(sleep.waiting.wait(), timeout=5)

    assert (runs, sleep.delays) == ([], [2])
    assert await job.readiness_check() is None
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# Health's file reconciler (wave 3 NOTE): a run moves or removes files on disk
# and records that in the database; cancelled halfway, the two disagree. With
# drain_on_stop the run in flight finishes before the job stops.
@pytest.mark.asyncio
@pytest.mark.parametrize("drain", [True, False])
async def test_stop_lets_a_draining_job_finish_its_run(drain: bool) -> None:
    started = asyncio.Event()
    proceed = asyncio.Event()
    finished: list[str] = []

    async def reconcile() -> None:
        started.set()
        await proceed.wait()
        finished.append("run")

    job = PeriodicJob("reconcile", reconcile, interval_seconds=30, drain_on_stop=drain)
    workers = SupervisedWorkers(stop_timeout_seconds=5)
    await workers.start({job.name: job})
    await asyncio.wait_for(started.wait(), timeout=5)

    stopping = asyncio.create_task(workers.stop())
    await asyncio.sleep(0.05)
    assert not stopping.done() if drain else stopping.done()
    proceed.set()
    await asyncio.wait_for(stopping, timeout=5)

    assert finished == (["run"] if drain else [])


@pytest.mark.asyncio
async def test_stop_timeout_bounds_a_draining_job() -> None:
    # backend-kit #68: the timeout stays the hard bound; past it stop() returns with
    # the run still going (the loop's teardown then cancels it).
    started = asyncio.Event()
    proceed = asyncio.Event()
    finished: list[str] = []

    async def reconcile() -> None:
        started.set()
        await proceed.wait()
        finished.append("run")

    job = PeriodicJob("reconcile", reconcile, interval_seconds=30, drain_on_stop=True)
    workers = SupervisedWorkers(stop_timeout_seconds=0.05)
    await workers.start({job.name: job})
    await asyncio.wait_for(started.wait(), timeout=5)

    await asyncio.wait_for(workers.stop(), timeout=5)
    assert finished == []
    proceed.set()
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_restart_after_a_timed_out_stop_never_runs_the_job_twice_at_once() -> None:
    started = asyncio.Event()
    proceed = asyncio.Event()
    running = 0
    peak = 0

    async def reconcile() -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        started.set()
        try:
            await proceed.wait()
        finally:
            running -= 1

    job = PeriodicJob("reconcile", reconcile, interval_seconds=30, drain_on_stop=True)
    workers = SupervisedWorkers(stop_timeout_seconds=0.05)
    await workers.start({job.name: job})
    await asyncio.wait_for(started.wait(), timeout=5)
    await asyncio.wait_for(workers.stop(), timeout=5)

    with pytest.raises(RuntimeError, match="still running: reconcile"):
        await workers.start({job.name: job})
    assert peak == 1

    # Once the abandoned run has ended, the job starts again.
    proceed.set()
    for _ in range(20):
        await asyncio.sleep(0)
    started.clear()
    proceed.clear()
    await workers.start({job.name: job})
    await asyncio.wait_for(started.wait(), timeout=5)
    assert peak == 1
    proceed.set()
    await asyncio.wait_for(workers.stop(), timeout=5)


# Health's readiness fails when the reconciler has not succeeded for a while:
# a job that keeps failing (or hangs) must not look healthy forever.
@pytest.mark.asyncio
async def test_a_job_whose_last_success_is_too_old_is_not_ready() -> None:
    now = [100.0]
    sleep = GatedSleep()
    outcomes: list[Exception | None] = [None, RuntimeError("mount gone"), None]

    async def reconcile() -> None:
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome

    job = PeriodicJob(
        "reconcile",
        reconcile,
        interval_seconds=30,
        stale_after_seconds=60,
        sleep=sleep,
        clock=lambda: now[0],
    )
    task = asyncio.create_task(job())
    await asyncio.wait_for(sleep.waiting.wait(), timeout=5)
    assert await job.readiness_check() is None

    now[0] = 140.0
    await sleep.release()  # the second run fails
    await asyncio.wait_for(sleep.waiting.wait(), timeout=5)
    assert await job.readiness_check() is None, "40 s since the last success"

    now[0] = 161.0
    assert reason(await job.readiness_check()) == "periodic_job_stale: reconcile"

    await sleep.release()  # the third run succeeds
    await asyncio.wait_for(sleep.waiting.wait(), timeout=5)
    assert await job.readiness_check() is None
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
