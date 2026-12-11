from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Lock
from time import sleep
from types import SimpleNamespace

import inator_backend_kit.auth as auth_module
import inator_backend_kit.security as security_module
import pytest
from fastapi import FastAPI, Request
from pydantic import BaseModel
from sqlalchemy import Integer, String, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    AuthConfig,
    BrowserSessionConfig,
    IntegerBrowserSessionMixin,
    PasswordWorkLimiter,
    SecurityConfig,
    cleanup_browser_sessions,
    create_auth_router,
)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String, unique=True)
    password_hash: Mapped[str] = mapped_column(String)
    email: Mapped[str | None] = mapped_column(String, nullable=True)


class BrowserSession(IntegerBrowserSessionMixin, Base):
    __tablename__ = "browser_sessions"


class UpdateMe(BaseModel):
    email: str | None = None


async def unused_dependency():
    raise AssertionError("dependency should be passed explicitly")


def auth_request() -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": "/auth/login",
            "raw_path": b"/auth/login",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("api.test", 443),
        }
    )


def route_endpoint(router, suffix: str, method: str):
    return next(
        route.endpoint
        for route in router.routes
        if route.path.endswith(suffix) and method in route.methods
    )


@pytest.mark.asyncio
async def test_password_work_is_off_loop_and_strictly_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_lock = Lock()
    active = 0
    peak = 0

    def slow_hash(password: str) -> str:
        nonlocal active, peak
        with state_lock:
            active += 1
            peak = max(peak, active)
        sleep(0.04)
        with state_lock:
            active -= 1
        return f"hashed:{password}"

    monkeypatch.setattr(security_module, "hash_password", slow_hash)
    limiter = PasswordWorkLimiter(max_concurrency=2)
    ticks = 0
    stop_ticker = asyncio.Event()

    async def ticker() -> None:
        nonlocal ticks
        while not stop_ticker.is_set():
            ticks += 1
            await asyncio.sleep(0.002)

    ticker_task = asyncio.create_task(ticker())
    results = await asyncio.gather(
        *(limiter.hash_password(str(index)) for index in range(8))
    )
    stop_ticker.set()
    await ticker_task

    assert results == [f"hashed:{index}" for index in range(8)]
    assert peak == 2
    assert ticks >= 10
    await limiter.wait_idle()


@pytest.mark.asyncio
async def test_cancel_keeps_password_capacity_until_worker_finishes() -> None:
    first_started = Event()
    release_first = Event()
    second_started = Event()

    def blocking(operation: str) -> str:
        if operation == "first":
            first_started.set()
            assert release_first.wait(timeout=2)
        else:
            second_started.set()
        return operation

    limiter = PasswordWorkLimiter(max_concurrency=1)
    first = asyncio.create_task(limiter.run(blocking, "first"))
    assert await asyncio.to_thread(first_started.wait, 1)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    second = asyncio.create_task(limiter.run(blocking, "second"))
    await asyncio.sleep(0.03)
    assert not second_started.is_set()

    idle = asyncio.create_task(limiter.wait_idle())
    await asyncio.sleep(0)
    assert not idle.done()

    release_first.set()
    assert await second == "second"
    await idle


@pytest.mark.asyncio
async def test_login_releases_read_transaction_before_password_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResult:
        def scalars(self):
            return self

        def all(self):
            return [
                SimpleNamespace(
                    id=7,
                    password_hash="stored-password-hash",
                )
            ]

    class FakeSession:
        rollback_calls = 0

        async def execute(self, _statement):
            return FakeResult()

        async def rollback(self) -> None:
            self.rollback_calls += 1

    db = FakeSession()

    def verify(_password: str, _stored_hash: str) -> bool:
        assert db.rollback_calls == 1
        return True

    monkeypatch.setattr(auth_module, "verify_password", verify)
    cfg = AuthConfig(
        user_model=User,
        get_db=unused_dependency,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda user: {"id": user.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda _user, _payload: None,
        invite_model=None,
    )
    login = route_endpoint(create_auth_router(cfg), "/login", "POST")

    tokens = await login(
        SimpleNamespace(username="casey", password="correct horse"),
        request=auth_request(),
        db=db,
    )

    assert tokens.access_token
    assert db.rollback_calls == 1


def _session(
    *,
    user_id: int,
    token: str,
    expires_at: datetime,
    revoked_at: datetime | None = None,
) -> BrowserSession:
    return BrowserSession(
        user_id=user_id,
        current_jti_hash=token,
        expires_at=expires_at,
        revoked_at=revoked_at,
    )


@pytest.mark.asyncio
async def test_browser_session_cleanup_is_retained_and_batch_bounded(
    tmp_path: Path,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cleanup.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    now = datetime.now(timezone.utc)
    try:
        async with sessions() as db:
            user = User(
                username="casey",
                password_hash="unused",
                email=None,
            )
            db.add(user)
            await db.flush()
            db.add_all(
                [
                    _session(
                        user_id=user.id,
                        token="1" * 64,
                        expires_at=now - timedelta(days=10),
                    ),
                    _session(
                        user_id=user.id,
                        token="2" * 64,
                        expires_at=now - timedelta(days=9),
                    ),
                    _session(
                        user_id=user.id,
                        token="3" * 64,
                        expires_at=now + timedelta(days=20),
                        revoked_at=now - timedelta(days=8),
                    ),
                    _session(
                        user_id=user.id,
                        token="4" * 64,
                        expires_at=now + timedelta(days=20),
                        revoked_at=now - timedelta(hours=1),
                    ),
                    _session(
                        user_id=user.id,
                        token="5" * 64,
                        expires_at=now + timedelta(days=20),
                    ),
                ]
            )
            await db.commit()

        async with sessions() as db:
            assert (
                await cleanup_browser_sessions(
                    BrowserSession,
                    db,
                    retention=timedelta(days=7),
                    batch_size=2,
                    now=now,
                )
                == 2
            )
            await db.commit()
            assert (
                await cleanup_browser_sessions(
                    BrowserSession,
                    db,
                    retention=timedelta(days=7),
                    batch_size=2,
                    now=now,
                )
                == 1
            )
            await db.commit()
            assert (
                await cleanup_browser_sessions(
                    BrowserSession,
                    db,
                    retention=timedelta(days=7),
                    batch_size=2,
                    now=now,
                )
                == 0
            )
            remaining = set(
                (
                    await db.execute(
                        select(BrowserSession.current_jti_hash).order_by(
                            BrowserSession.current_jti_hash
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert remaining == {"4" * 64, "5" * 64}
    finally:
        await engine.dispose()


def test_password_and_cleanup_bounds_fail_closed() -> None:
    for invalid in (0, -1, 65, True):
        with pytest.raises(ValueError):
            PasswordWorkLimiter(invalid)

    for kwargs in (
        {"cleanup_interval": timedelta(0)},
        {"cleanup_retention": timedelta(0)},
        {"cleanup_batch_size": 0},
        {"cleanup_batch_size": 10_001},
        {"cleanup_batch_size": True},
    ):
        with pytest.raises(ValueError):
            BrowserSessionConfig(**kwargs)


@pytest.mark.asyncio
async def test_browser_session_cleanup_lifespan_retries_and_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    recovered = asyncio.Event()

    class FakeCleanupSession:
        commit_calls = 0
        rollback_calls = 0

        async def commit(self) -> None:
            self.commit_calls += 1

        async def rollback(self) -> None:
            self.rollback_calls += 1

    db = FakeCleanupSession()

    async def get_db():
        yield db

    async def flaky_cleanup(*_args, **_kwargs) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient cleanup failure")
        recovered.set()
        return 0

    monkeypatch.setattr(auth_module, "cleanup_browser_sessions", flaky_cleanup)
    cfg = AuthConfig(
        user_model=User,
        get_db=get_db,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda user: {"id": user.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda _user, _payload: None,
        invite_model=None,
        browser_session=BrowserSessionConfig(
            session_model=BrowserSession,
            cleanup_interval=timedelta(milliseconds=5),
        ),
    )
    app = FastAPI()
    app.include_router(create_auth_router(cfg))

    async with app.router.lifespan_context(app):
        await asyncio.wait_for(recovered.wait(), timeout=1)
    stopped_at = calls
    await asyncio.sleep(0.02)

    assert calls == stopped_at
    assert db.rollback_calls == 1
    assert db.commit_calls >= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cut", ["error", "swallowed"])
async def test_browser_session_cleanup_stops_when_its_cancel_becomes_a_database_error(
    monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    # A shutdown that lands while a batch talks to the database: the driver
    # may turn the cancel into its own error (SQLAlchemy's PendingRollbackError
    # from the rollback) or swallow it. The loop still stops; the lifespan's
    # exit returns.
    started = asyncio.Event()

    class FakeCleanupSession:
        async def commit(self) -> None:
            pass

        async def rollback(self) -> None:
            pass

    async def get_db():
        yield FakeCleanupSession()

    async def cleanup_cut_by_shutdown(*_args, **_kwargs) -> int:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if cut == "error":
                raise RuntimeError(
                    "Can't reconnect until invalid transaction is rolled back"
                ) from None
        return 0

    monkeypatch.setattr(auth_module, "cleanup_browser_sessions", cleanup_cut_by_shutdown)
    cfg = AuthConfig(
        user_model=User,
        get_db=get_db,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda user: {"id": user.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda _user, _payload: None,
        invite_model=None,
        browser_session=BrowserSessionConfig(
            session_model=BrowserSession,
            cleanup_interval=timedelta(hours=1),
        ),
    )
    app = FastAPI()
    app.include_router(create_auth_router(cfg))

    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.wait_for(lifespan.__aexit__(None, None, None), timeout=1)
    assert not [
        task
        for task in asyncio.all_tasks()
        if task.get_name() == "inator-browser-session-cleanup" and not task.done()
    ]


@pytest.mark.asyncio
async def test_auth_lifespan_composes_with_application_lifespan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    cleanup_started = asyncio.Event()

    @asynccontextmanager
    async def application_lifespan(_app: FastAPI) -> AsyncIterator[None]:
        events.append("application-start")
        try:
            yield
        finally:
            events.append("application-stop")

    class FakeCleanupSession:
        async def commit(self) -> None:
            events.append("cleanup-commit")

        async def rollback(self) -> None:
            events.append("cleanup-rollback")

    async def get_db():
        assert events == ["application-start"]
        yield FakeCleanupSession()

    async def observed_cleanup(*_args, **_kwargs) -> int:
        events.append("cleanup")
        cleanup_started.set()
        return 0

    monkeypatch.setattr(auth_module, "cleanup_browser_sessions", observed_cleanup)
    cfg = AuthConfig(
        user_model=User,
        get_db=get_db,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda user: {"id": user.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda _user, _payload: None,
        invite_model=None,
        browser_session=BrowserSessionConfig(
            session_model=BrowserSession,
            cleanup_interval=timedelta(hours=1),
        ),
    )
    app = FastAPI(lifespan=application_lifespan)
    app.include_router(create_auth_router(cfg))

    async with app.router.lifespan_context(app):
        await asyncio.wait_for(cleanup_started.wait(), timeout=1)
        assert events == ["application-start", "cleanup", "cleanup-commit"]

    assert events[-1] == "application-stop"
    assert "cleanup-rollback" not in events


@pytest.mark.asyncio
async def test_cleanup_query_never_exceeds_configured_batch(
    tmp_path: Path,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'batch.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    try:
        async with sessions() as db:
            user = User(username="jordan", password_hash="unused", email=None)
            db.add(user)
            await db.flush()
            expired = datetime.now(timezone.utc) - timedelta(days=30)
            db.add_all(
                [
                    _session(
                        user_id=user.id,
                        token=f"{index:064x}",
                        expires_at=expired,
                    )
                    for index in range(25)
                ]
            )
            await db.commit()

        async with sessions() as db:
            removed = await cleanup_browser_sessions(
                BrowserSession,
                db,
                retention=timedelta(days=1),
                batch_size=7,
            )
            await db.commit()
            remaining = (
                await db.execute(select(func.count()).select_from(BrowserSession))
            ).scalar_one()
        assert removed == 7
        assert remaining == 18
    finally:
        await engine.dispose()
