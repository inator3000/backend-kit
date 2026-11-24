"""An installation's notifications, wired from what it has configured: the
channels, the delivery and prune jobs, the routes and the senders' shutdown."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI, Header, HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker

from inator_backend_kit import SupervisedWorkers
from inator_backend_kit.notifications import (
    DELIVERY_JOB,
    PRUNE_JOB,
    Channel,
    InstallationNotifications,
    NtfySender,
    notifications_for_installation,
    ntfy_sender_from_env,
)
from inator_backend_kit.testing import sqlite_test_engine
from tests.test_notifications import (
    EVENTS,
    T0,
    TABLES,
    Base,
    FakePush,
    Notification,
    a_user,
    deliveries,
    tell,
)


@dataclass
class FakeInstallationPush:
    """What the wiring needs of ``InstallationPush``: a sender and ``aclose``."""

    sender: FakePush = field(default_factory=FakePush)
    closed: int = 0
    fail_on_close: bool = False

    async def aclose(self) -> None:
        self.closed += 1
        if self.fail_on_close:
            raise RuntimeError("push client broke")


class FakeNtfy(NtfySender):
    def __init__(self) -> None:
        super().__init__()
        self.closed = 0

    async def aclose(self) -> None:
        self.closed += 1


@pytest_asyncio.fixture
async def db(tmp_path):
    engine = sqlite_test_engine(tmp_path / "notifications.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def test_the_channels_follow_what_the_installation_has(db) -> None:
    inbox_only = notifications_for_installation(EVENTS, TABLES, db, ntfy=False)
    everything = notifications_for_installation(
        EVENTS, TABLES, db, push=FakeInstallationPush(), environ={}
    )
    no_push = notifications_for_installation(EVENTS, TABLES, db, environ={})

    assert tuple(inbox_only.notifier.available) == (Channel.INBOX,)
    assert inbox_only.ntfy is None
    assert tuple(everything.notifier.available) == (Channel.INBOX, Channel.PUSH, Channel.NTFY)
    assert tuple(no_push.notifier.available) == (Channel.INBOX, Channel.NTFY)


def test_the_ntfy_sender_links_to_the_public_origin_and_names_a_bad_variable() -> None:
    sender = ntfy_sender_from_env({"BROWSER_SESSION_PUBLIC_ORIGIN": "https://thing.example.test/"})
    assert sender.public_origin == "https://thing.example.test"
    assert ntfy_sender_from_env({}).public_origin is None

    with pytest.raises(Exception, match="NTFY_ALLOWED_NETWORKS"):
        ntfy_sender_from_env({"NTFY_ALLOWED_NETWORKS": "not-a-network"})


@pytest.mark.asyncio
async def test_the_delivery_job_delivers_queued_pushes(db) -> None:
    push = FakeInstallationPush()
    wired = notifications_for_installation(EVENTS, TABLES, db, push=push, ntfy=False)
    user = await a_user(db)
    await tell(db, wired.notifier, user, event="maintenance.digest", now=None)
    jobs = wired.periodic_jobs(delivery_initial_delay_seconds=0.0)
    assert set(jobs) == {DELIVERY_JOB, PRUNE_JOB}

    workers = SupervisedWorkers()
    await workers.start({DELIVERY_JOB: jobs[DELIVERY_JOB]})
    try:
        # Until the round has recorded the delivery (stopping mid-round
        # would cancel it between the send and the commit).
        for _ in range(1000):
            if [row.status for row in await deliveries(db)] == ["sent"]:
                break
            await asyncio.sleep(0.01)
    finally:
        await workers.stop()

    assert [shown["user"] for shown in push.sender.shown] == [user]
    assert [row.status for row in await deliveries(db)] == ["sent"]


@pytest.mark.asyncio
async def test_prune_forgets_old_notifications(db) -> None:
    wired = notifications_for_installation(EVENTS, TABLES, db, ntfy=False)
    user = await a_user(db)
    await tell(db, wired.notifier, user, now=T0 - timedelta(days=400))

    await wired.prune()

    async with db() as session:
        assert (await session.execute(sa.select(sa.func.count()).select_from(Notification))).scalar() == 0


@pytest.mark.asyncio
async def test_aclose_closes_both_senders_once_even_when_push_fails(db) -> None:
    push = FakeInstallationPush(fail_on_close=True)
    ntfy = FakeNtfy()
    wired = notifications_for_installation(EVENTS, TABLES, db, push=push, ntfy=ntfy)

    with pytest.raises(RuntimeError, match="push client broke"):
        await wired.aclose()
    await wired.aclose()

    assert (push.closed, ntfy.closed) == (1, 1)


@pytest.mark.asyncio
async def test_the_router_offers_ntfy_settings_only_with_ntfy(db) -> None:
    async def current_user(x_user: str = Header()) -> Any:
        try:
            return type("U", (), {"id": UUID(x_user)})()
        except ValueError:
            raise HTTPException(401) from None

    async def get_db():
        async with db() as session:
            yield session

    user = await a_user(db)

    async def preferences(wired: InstallationNotifications) -> dict[str, Any]:
        app = FastAPI()
        app.include_router(wired.router(get_db, current_user), prefix="/api")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"X-User": str(user)},
        ) as http:
            response = await http.get("/api/notifications/preferences")
        assert response.status_code == 200
        return response.json()

    with_ntfy = await preferences(notifications_for_installation(EVENTS, TABLES, db, environ={}))
    without = await preferences(notifications_for_installation(EVENTS, TABLES, db, ntfy=False))

    def offered(answer: dict[str, Any]) -> list[str]:
        return [channel["key"] for channel in answer["channels"] if channel["available"]]

    assert offered(with_ntfy) == ["inbox", "ntfy"]
    assert offered(without) == ["inbox"]
    assert with_ntfy["ntfy"] is not None
