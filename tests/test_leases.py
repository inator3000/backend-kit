"""``LeaseQueue`` on SQLite (one worker, no ``SKIP LOCKED``) and its
configuration errors. The concurrent behaviour is in test_leases_postgres."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from inator_backend_kit.leases import LeaseColumns, LeaseQueue, exponential_backoff
from inator_backend_kit.testing import sqlite_test_engine

metadata = sa.MetaData()
outbox = sa.Table(
    "outbox",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("lock_token", sa.String(36)),
    sa.Column("locked_until", sa.DateTime(timezone=True)),
    sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
    sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
)
COLUMNS = LeaseColumns(
    token="lock_token",
    expires_at="locked_until",
    available_at="next_attempt_at",
    attempts="attempts",
    last_error=None,
)
T0 = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_a_single_worker_claims_reclaims_and_completes_on_sqlite(
    tmp_path: Path,
) -> None:
    engine = sqlite_test_engine(tmp_path / "queue.db")
    queue = LeaseQueue(outbox, lease_seconds=30, columns=COLUMNS, max_attempts=3)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(metadata.create_all)
            await connection.execute(outbox.insert(), [{"next_attempt_at": T0}] * 2)

        async with engine.begin() as connection:
            first = await queue.claim(connection, limit=5, now=T0)
            assert [lease.id for lease in first] == [1, 2]
            assert isinstance(first[0].token, str)
            assert await queue.claim(connection, now=T0 + timedelta(seconds=10)) == []
            assert await queue.complete(connection, first[1])

        # The same calls on an ORM session, as the applications hold them.
        async with AsyncSession(engine) as session:
            [again] = await queue.claim(session, now=T0 + timedelta(seconds=31))
            assert (again.id, again.attempts) == (1, 2)
            assert not await queue.complete(session, first[0])
            assert await queue.complete(session, again)
            assert await queue.claim(session, now=T0 + timedelta(days=1)) == []
            await session.commit()
    finally:
        await engine.dispose()


def test_a_queue_names_what_its_table_lacks() -> None:
    with pytest.raises(ValueError, match="no column 'last_error'"):
        LeaseQueue(outbox, lease_seconds=30, columns=LeaseColumns(
            token="lock_token", expires_at="locked_until",
            available_at="next_attempt_at", attempts="attempts",
        ))
    with pytest.raises(ValueError, match="attempts column"):
        LeaseQueue(
            outbox,
            lease_seconds=30,
            columns=LeaseColumns(
                token="lock_token", expires_at="locked_until",
                available_at="next_attempt_at", attempts=None, last_error=None,
            ),
            max_attempts=3,
        )
    with pytest.raises(ValueError, match="lease_seconds"):
        LeaseQueue(outbox, lease_seconds=0, columns=COLUMNS)

    pairs = sa.Table(
        "pairs",
        sa.MetaData(),
        sa.Column("a", sa.Integer, primary_key=True),
        sa.Column("b", sa.Integer, primary_key=True),
    )
    with pytest.raises(ValueError, match="single-column primary key"):
        LeaseQueue(pairs, lease_seconds=30, columns=COLUMNS)


def test_the_default_backoff_doubles_up_to_its_cap() -> None:
    delay = exponential_backoff(5, 3600)

    assert [delay(n) for n in (1, 2, 3, 4)] == [5, 10, 20, 40]
    assert delay(10_000) == 3600


@pytest.mark.asyncio
async def test_a_zero_lease_is_refused_rather_than_replaced(tmp_path: Path) -> None:
    engine = sqlite_test_engine(tmp_path / "queue.db")
    queue = LeaseQueue(outbox, lease_seconds=30, columns=COLUMNS)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(metadata.create_all)
            await connection.execute(outbox.insert(), [{"next_attempt_at": T0}])
            with pytest.raises(ValueError, match="lease_seconds"):
                await queue.claim(connection, lease_seconds=0, now=T0)
            [lease] = await queue.claim(connection, now=T0)
            with pytest.raises(ValueError, match="lease_seconds"):
                await queue.extend(connection, lease, lease_seconds=0, now=T0)
    finally:
        await engine.dispose()
