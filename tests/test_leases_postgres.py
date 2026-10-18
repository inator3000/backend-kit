"""``LeaseQueue`` on PostgreSQL: concurrent claimers, reclaim after expiry,
token-checked outcomes, the attempt cap. Skipped without
``INATOR_TEST_POSTGRES_URL``; CI's PostgreSQL job runs it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from inator_backend_kit.leases import (
    EXPIRED_ON_LAST_ATTEMPT,
    LeaseQueue,
    exponential_backoff,
)

pytest_plugins = ["inator_backend_kit.testing"]

metadata = sa.MetaData()
jobs = sa.Table(
    "jobs",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("workspace", sa.Text, nullable=False, server_default="a"),
    sa.Column("lease_token", sa.Uuid),
    sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
    sa.Column("available_at", sa.DateTime(timezone=True)),
    sa.Column("attempt_count", sa.Integer, nullable=False, server_default="0"),
    sa.Column("last_error", sa.Text),
    sa.Column("delivered_at", sa.DateTime(timezone=True)),
)

T0 = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


@pytest_asyncio.fixture
async def engine(postgres_database: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        make_url(postgres_database).set(drivername="postgresql+asyncpg"), pool_size=12
    )
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
    try:
        yield engine
    finally:
        await engine.dispose()


async def add_jobs(engine: AsyncEngine, count: int, **values: object) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            jobs.insert(),
            [{"id": n, "available_at": T0, **values} for n in range(1, count + 1)],
        )


async def row(engine: AsyncEngine, job_id: int = 1) -> sa.RowMapping:
    async with engine.connect() as connection:
        return (await connection.execute(jobs.select().where(jobs.c.id == job_id))).mappings().one()


@pytest.mark.asyncio
async def test_concurrent_claimers_never_share_a_row_and_never_wait(
    engine: AsyncEngine,
) -> None:
    await add_jobs(engine, 20)
    queue = LeaseQueue(jobs, lease_seconds=30)
    workers = 8
    claimed_all = asyncio.Barrier(workers)

    async def worker() -> list[int]:
        # Every worker keeps its claim transaction open until all have
        # claimed: a claimer that waited for another's row lock would never
        # reach the barrier.
        async with engine.begin() as connection:
            leases = await queue.claim(connection, limit=3, now=at(1))
            await claimed_all.wait()
        return [lease.id for lease in leases]

    results = await asyncio.wait_for(
        asyncio.gather(*(worker() for _ in range(workers))), timeout=30
    )

    ids = [job_id for result in results for job_id in result]
    assert sorted(ids) == list(range(1, 21))
    assert all(len(result) <= 3 for result in results)


@pytest.mark.asyncio
async def test_an_expired_lease_is_claimed_again_and_the_old_token_is_refused(
    engine: AsyncEngine,
) -> None:
    await add_jobs(engine, 1)
    queue = LeaseQueue(jobs, lease_seconds=30)

    async with engine.begin() as connection:
        [first] = await queue.claim(connection, now=at(0))
    async with engine.begin() as connection:
        assert await queue.claim(connection, now=at(29)) == []
    async with engine.begin() as connection:
        [second] = await queue.claim(connection, now=at(31))

    assert (first.attempts, second.attempts) == (1, 2)
    assert first.token != second.token
    assert second.expires_at == at(61)

    async with engine.begin() as connection:
        assert not await queue.complete(connection, first, values={"delivered_at": at(32)})
        assert not await queue.fail(connection, first, error="late", now=at(32))
        assert await queue.extend(connection, first, now=at(32)) is None
    assert (await row(engine))["lease_token"] == second.token

    async with engine.begin() as connection:
        assert await queue.complete(connection, second, values={"delivered_at": at(33)})
    done = await row(engine)
    assert (
        done["lease_token"],
        done["available_at"],
        done["delivered_at"],
        done["attempt_count"],
    ) == (None, None, at(33), 2)
    async with engine.begin() as connection:
        assert await queue.claim(connection, now=at(10_000)) == []


@pytest.mark.asyncio
async def test_a_failure_waits_for_its_backoff_and_counts_an_attempt(
    engine: AsyncEngine,
) -> None:
    await add_jobs(engine, 1)
    queue = LeaseQueue(
        jobs, lease_seconds=30, backoff=exponential_backoff(10, 3600)
    )

    async with engine.begin() as connection:
        [lease] = await queue.claim(connection, now=at(0))
        assert await queue.fail(connection, lease, error="x" * 5000, now=at(5))
    failed = await row(engine)
    assert failed["available_at"] == at(15)
    assert failed["lease_token"] is None
    assert len(failed["last_error"]) == 2000

    async with engine.begin() as connection:
        assert await queue.claim(connection, now=at(14)) == []
        [again] = await queue.claim(connection, now=at(15))
        assert again.attempts == 2
        assert await queue.fail(connection, again, now=at(20))
    assert (await row(engine))["available_at"] == at(40)


@pytest.mark.asyncio
async def test_a_retry_that_was_not_the_rows_fault_gives_the_attempt_back(
    engine: AsyncEngine,
) -> None:
    await add_jobs(engine, 1)
    queue = LeaseQueue(jobs, lease_seconds=30, max_attempts=1)

    async with engine.begin() as connection:
        [lease] = await queue.claim(connection, now=at(0))
        assert await queue.fail(
            connection, lease, retry_after=120, count_attempt=False, now=at(1)
        )
    delayed = await row(engine)
    assert (delayed["attempt_count"], delayed["available_at"]) == (0, at(121))

    async with engine.begin() as connection:
        [again] = await queue.claim(connection, now=at(121))
    assert again.attempts == 1


@pytest.mark.asyncio
async def test_the_last_attempt_closes_the_row_whether_it_fails_or_dies(
    engine: AsyncEngine,
) -> None:
    await add_jobs(engine, 2)
    queue = LeaseQueue(jobs, lease_seconds=30, max_attempts=2, backoff=lambda _: 0)

    # Row 1 fails twice: the second failure closes it.
    async with engine.begin() as connection:
        [one] = await queue.claim(connection, where=[jobs.c.id == 1], now=at(0))
        assert await queue.fail(connection, one, error="first", now=at(1))
        [one] = await queue.claim(connection, where=[jobs.c.id == 1], now=at(2))
        assert one.attempts == 2
        assert await queue.fail(connection, one, error="second", now=at(3))
    closed = await row(engine, 1)
    assert (closed["available_at"], closed["last_error"], closed["attempt_count"]) == (
        None,
        "second",
        2,
    )

    # Row 2's worker dies during the last attempt: once the lease runs out,
    # the row is closed and reported, not offered for a third attempt.
    async with engine.begin() as connection:
        [two] = await queue.claim(connection, where=[jobs.c.id == 2], now=at(0))
        assert await queue.fail(connection, two, now=at(1))
        [two] = await queue.claim(connection, where=[jobs.c.id == 2], now=at(2))
    async with engine.begin() as connection:
        assert await queue.claim(connection, now=at(33)) == []
    dead = await row(engine, 2)
    assert (dead["available_at"], dead["lease_token"], dead["last_error"]) == (
        None,
        None,
        EXPIRED_ON_LAST_ATTEMPT,
    )
    assert dead["attempt_count"] == 2


@pytest.mark.asyncio
async def test_a_permanent_error_closes_the_row_at_once(engine: AsyncEngine) -> None:
    await add_jobs(engine, 1)
    queue = LeaseQueue(jobs, lease_seconds=30, max_attempts=5)

    async with engine.begin() as connection:
        [lease] = await queue.claim(connection, now=at(0))
        assert await queue.fail(connection, lease, error="bad address", retry=False, now=at(1))

    assert (await row(engine))["available_at"] is None


@pytest.mark.asyncio
async def test_an_extended_lease_outlives_its_first_expiry(engine: AsyncEngine) -> None:
    await add_jobs(engine, 1)
    queue = LeaseQueue(jobs, lease_seconds=30)

    async with engine.begin() as connection:
        [lease] = await queue.claim(connection, now=at(0))
        extended = await queue.extend(connection, lease, now=at(25))
    assert extended is not None and extended.expires_at == at(55)

    async with engine.begin() as connection:
        assert await queue.claim(connection, now=at(40)) == []
        assert await queue.complete(connection, extended, delete=True)
    async with engine.connect() as connection:
        assert await connection.scalar(sa.select(sa.func.count()).select_from(jobs)) == 0


@pytest.mark.asyncio
async def test_claims_follow_the_filter_and_order_given(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            jobs.insert(),
            [
                {"id": 1, "workspace": "a", "available_at": at(0)},
                {"id": 2, "workspace": "b", "available_at": at(0)},
                {"id": 3, "workspace": "b", "available_at": at(-5)},
                {"id": 4, "workspace": "b", "available_at": at(60)},
            ],
        )
    queue = LeaseQueue(jobs, lease_seconds=30)

    async with engine.begin() as connection:
        oldest = await queue.claim(connection, where=[jobs.c.workspace == "b"], now=at(1))
        newest = await queue.claim(
            connection,
            where=[jobs.c.workspace == "b"],
            order_by=[jobs.c.id.desc()],
            now=at(1),
        )

    # Row 4 is not due yet; row 1 is outside the filter.
    assert [lease.id for lease in oldest] == [3]
    assert [lease.id for lease in newest] == [2]


@pytest.mark.asyncio
async def test_a_recurring_job_reopened_on_completion_starts_each_run_afresh(
    engine: AsyncEngine,
) -> None:
    await add_jobs(engine, 1)
    queue = LeaseQueue(jobs, lease_seconds=30, max_attempts=2, backoff=lambda n: 10 * n)

    # More successful runs than max_attempts: none of them uses up an attempt.
    for run in range(4):
        async with engine.begin() as connection:
            assert await queue.claim(connection, now=at(3600 * run - 1)) == []
            [lease] = await queue.claim(connection, now=at(3600 * run))
            assert lease.attempts == 1
            assert await queue.complete(
                connection, lease, values={"available_at": at(3600 * (run + 1))}
            )

    # A failure after them backs off as a first failure does.
    async with engine.begin() as connection:
        [lease] = await queue.claim(connection, now=at(3600 * 4))
        assert await queue.fail(connection, lease, now=at(3600 * 4))
    assert (await row(engine))["available_at"] == at(3600 * 4 + 10)
