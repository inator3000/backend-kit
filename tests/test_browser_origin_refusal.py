"""A browser request from an origin the app does not allow.

The 403 says which origin the browser sent and which address the app expects,
so the sign-in page can send the user there, and the server log tells the
admin the same once per origin.
"""

from __future__ import annotations

import logging

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from sqlalchemy import Integer, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    AuthConfig,
    BrowserSessionConfig,
    IntegerBrowserSessionMixin,
    SecurityConfig,
    create_auth_router,
)
from inator_backend_kit.auth import ORIGIN_NOT_ALLOWED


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


class _NoRows:
    def scalar_one_or_none(self):
        return None


class _Session:
    """Logout without a cookie reads nothing; a sign-in finds no user."""

    async def execute(self, _statement):
        return _NoRows()

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass


async def _unused():
    raise AssertionError("not reached")


def _app(**browser: object) -> FastAPI:
    async def get_db():
        yield _Session()

    app = FastAPI()
    app.include_router(
        create_auth_router(
            AuthConfig(
                user_model=User,
                get_db=get_db,
                get_current_user=_unused,
                security=SecurityConfig(
                    secret="test-secret-that-is-at-least-32-bytes-long"
                ),
                user_out_fn=lambda current: {"id": current.id},
                update_me_schema=UpdateMe,
                apply_update_fn=lambda current, payload: None,
                invite_model=None,
                browser_session=BrowserSessionConfig(
                    cookie_path="/auth",
                    session_model=BrowserSession,
                    **browser,
                ),
            )
        )
    )
    return app


def _client(app: FastAPI, base_url: str = "https://api.test") -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url=base_url)


@pytest.mark.asyncio
async def test_a_foreign_origin_learns_the_configured_address() -> None:
    app = _app(public_origin="https://family.example")

    async with _client(app) as client:
        refused = await client.post(
            "/auth/logout", headers={"Origin": "http://FAMILY.example:80"}
        )
        signing_in = await client.post(
            "/auth/login",
            json={"username": "casey", "password": "correct horse"},
            headers={"Origin": "https://192.168.1.20"},
        )

    assert refused.status_code == 403
    assert refused.json() == {
        "detail": {
            "code": ORIGIN_NOT_ALLOWED,
            "message": "Origin not allowed",
            "params": {
                "origin": "http://family.example",
                "expected_origin": "https://family.example",
                "source": "configured",
            },
        }
    }
    assert "set-cookie" not in refused.headers
    assert signing_in.status_code == 403
    assert signing_in.json()["detail"]["code"] == "origin_not_allowed"
    assert signing_in.json()["detail"]["params"]["origin"] == "https://192.168.1.20"


@pytest.mark.asyncio
async def test_without_a_configured_address_the_derived_one_is_named() -> None:
    # What the server takes itself to be: behind a proxy that does not pass
    # the original host and scheme, this is the internal address.
    app = _app()

    async with _client(app, base_url="http://backend:8000") as client:
        refused = await client.post(
            "/auth/logout", headers={"Origin": "https://family.example"}
        )

    assert refused.status_code == 403
    assert refused.json()["detail"]["params"] == {
        "origin": "https://family.example",
        "expected_origin": "http://backend:8000",
        "source": "request",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ("null", "family.example", "https://a.example/x"))
async def test_an_origin_that_does_not_parse_is_named_as_null(origin: str) -> None:
    app = _app(public_origin="https://family.example")

    async with _client(app) as client:
        refused = await client.post("/auth/logout", headers={"Origin": origin})

    assert refused.status_code == 403
    detail = refused.json()["detail"]
    assert detail["code"] == "origin_not_allowed"
    assert detail["params"] == {
        "origin": None,
        "expected_origin": "https://family.example",
        "source": "configured",
    }


@pytest.mark.asyncio
async def test_allowed_origins_and_the_public_origin_still_pass() -> None:
    app = _app(
        public_origin="https://family.example",
        allowed_origins=("https://family.lan.example",),
    )

    async with _client(app) as client:
        public = await client.post(
            "/auth/logout", headers={"Origin": "https://family.example"}
        )
        other = await client.post(
            "/auth/logout", headers={"Origin": "https://family.lan.example"}
        )
        unlisted = await client.post(
            "/auth/logout", headers={"Origin": "https://elsewhere.example"}
        )

    assert public.status_code == 200
    assert other.status_code == 200
    assert unlisted.status_code == 403
    # The one canonical address is named, not the extra ones.
    assert unlisted.json()["detail"]["params"]["expected_origin"] == (
        "https://family.example"
    )


@pytest.mark.asyncio
async def test_a_missing_origin_keeps_its_plain_refusal() -> None:
    app = _app(public_origin="https://family.example")

    async with _client(app) as client:
        refused = await client.post("/auth/logout")

    assert refused.status_code == 403
    assert refused.json() == {"detail": "Origin header required"}


@pytest.mark.asyncio
async def test_the_log_names_each_refused_origin_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = _app(public_origin="https://family.example")
    secret_cookie = "inator_refresh_token=do-not-log-this-token"

    with caplog.at_level(logging.WARNING, logger="inator_backend_kit"):
        async with _client(app) as client:
            for origin in (
                "https://127.0.0.1",
                "https://127.0.0.1",
                "https://localhost",
                "https://127.0.0.1",
            ):
                answer = await client.post(
                    "/auth/logout",
                    headers={"Origin": origin, "Cookie": secret_cookie},
                )
                assert answer.status_code == 403
            allowed = await client.post(
                "/auth/logout", headers={"Origin": "https://family.example"}
            )
            assert allowed.status_code == 200

    lines = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "refused browser origin" in record.getMessage()
    ]
    assert lines == [
        "refused browser origin 'https://127.0.0.1'; the app's address is "
        "'https://family.example' (BROWSER_SESSION_PUBLIC_ORIGIN; list other "
        "addresses in BROWSER_SESSION_ALLOWED_ORIGINS)",
        "refused browser origin 'https://localhost'; the app's address is "
        "'https://family.example' (BROWSER_SESSION_PUBLIC_ORIGIN; list other "
        "addresses in BROWSER_SESSION_ALLOWED_ORIGINS)",
    ]
    assert "do-not-log-this-token" not in caplog.text


@pytest.mark.asyncio
async def test_the_log_points_a_proxied_app_at_the_proxy(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = _app()

    with caplog.at_level(logging.WARNING, logger="inator_backend_kit"):
        async with _client(app, base_url="http://backend:8000") as client:
            await client.post(
                "/auth/logout", headers={"Origin": "https://family.example"}
            )

    (line,) = [
        record.getMessage()
        for record in caplog.records
        if "refused browser origin" in record.getMessage()
    ]
    assert "'https://family.example'" in line
    assert "'http://backend:8000'" in line
    assert "FORWARDED_ALLOW_IPS" in line
    assert "BROWSER_SESSION_PUBLIC_ORIGIN" in line


@pytest.mark.asyncio
async def test_a_flood_of_new_origins_does_not_flood_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = _app(public_origin="https://family.example")

    with caplog.at_level(logging.WARNING, logger="inator_backend_kit"):
        async with _client(app) as client:
            for number in range(100):
                await client.post(
                    "/auth/logout",
                    headers={"Origin": f"https://host{number}.example"},
                )

    lines = [r for r in caplog.records if "refused browser origin" in r.getMessage()]
    assert 1 <= len(lines) <= 20


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _refused_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if "refused browser origin" in record.getMessage()
    ]


def test_a_refused_origin_is_logged_again_after_the_interval(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from inator_backend_kit._auth_session_runtime import _RefusedOriginLog

    clock = _Clock()
    log = _RefusedOriginLog(interval=3600.0, clock=clock)
    with caplog.at_level(logging.WARNING, logger="inator_backend_kit"):
        log.refused("https://127.0.0.1", "https://family.example", "configured")
        clock.now = 3599.0
        log.refused("https://127.0.0.1", "https://family.example", "configured")
        clock.now = 3600.0
        log.refused("https://127.0.0.1", "https://family.example", "configured")

    assert len(_refused_lines(caplog)) == 2


def test_the_refused_origin_log_remembers_a_bounded_number_of_origins() -> None:
    from inator_backend_kit._auth_session_runtime import _RefusedOriginLog

    clock = _Clock()
    log = _RefusedOriginLog(interval=60.0, max_keys=8, burst=5, clock=clock)
    for window in range(10):
        clock.now = window * 60.0
        for number in range(5):
            log.refused(
                f"https://host{window}-{number}.example",
                "https://family.example",
                "configured",
            )

    # Memory stays bounded however many origins come by.
    assert len(log._seen) <= 8


@pytest.mark.asyncio
async def test_an_unparsable_origin_is_logged_cut_short(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = _app(public_origin="https://family.example")

    with caplog.at_level(logging.WARNING, logger="inator_backend_kit"):
        async with _client(app) as client:
            refused = await client.post("/auth/logout", headers={"Origin": "x" * 5000})

    assert refused.status_code == 403
    (line,) = _refused_lines(caplog)
    assert "x" * 200 in line
    assert "x" * 201 not in line
