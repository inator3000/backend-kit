"""POST /invites through the public router, backed by a real SQLite database."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi import Depends, FastAPI, Header
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import DateTime, String, Uuid, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    InvitesConfig,
    UUIDv7AuthUserMixin,
    UUIDv7InviteCodeMixin,
    create_invites_router,
    uuid7,
)
from inator_backend_kit.datetimes import as_utc


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, Base):
    __tablename__ = "users"


class InviteCode(UUIDv7InviteCodeMixin, Base):
    __tablename__ = "invite_codes"


class InviteWithoutExpiry(Base):
    """An invite table that predates expiry: revocation works, expiry cannot."""

    __tablename__ = "invites_without_expiry"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    code: Mapped[str] = mapped_column(String(64), unique=True)
    note: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    created_by_user_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    used_by_user_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


async def unused_dependency() -> None:
    raise AssertionError("wiring tests never serve a request")


def build_router(invite_model: type = InviteCode, **config: Any) -> None:
    create_invites_router(
        InvitesConfig(
            invite_model=invite_model,
            user_model=User,
            get_db=unused_dependency,
            get_current_user=unused_dependency,
            **config,
        )
    )


def expiry(value: str | None) -> datetime | None:
    """The response's expiry as an aware UTC datetime (SQLite returns naive)."""
    return None if value is None else as_utc(datetime.fromisoformat(value))


@dataclass
class InviteApi:
    client: AsyncClient
    sessions: async_sessionmaker[AsyncSession]
    invite_model: type

    async def add_user(self, username: str, *, is_admin: bool = False) -> UUID:
        async with self.sessions() as db:
            user = User(username=username, password_hash="unused", is_admin=is_admin)
            db.add(user)
            await db.commit()
            return user.id

    async def create(self, user_id: UUID, **body: Any) -> Response:
        return await self.client.post(
            "/invites",
            json=body,
            headers={"X-Test-User": str(user_id)},
        )

    async def assert_lifetime(
        self, user_id: UUID, lifetime: timedelta | None, **body: Any
    ) -> None:
        """Create one invite and check the lifetime it got, as sent and as stored."""
        before = datetime.now(timezone.utc)
        response = await self.create(user_id, **body)
        after = datetime.now(timezone.utc)

        assert response.status_code == 200, response.text
        created = response.json()
        [stored] = [row for row in await self.rows() if row.code == created["code"]]
        stored_expiry = None if stored.expires_at is None else as_utc(stored.expires_at)
        assert expiry(created["expires"]) == stored_expiry
        if lifetime is None:
            assert stored_expiry is None
        else:
            assert stored_expiry is not None
            assert before + lifetime <= stored_expiry <= after + lifetime

    async def rows(self) -> list[Any]:
        async with self.sessions() as db:
            return list((await db.execute(select(self.invite_model))).scalars())


@asynccontextmanager
async def invite_api(
    tmp_path: Path,
    *,
    invite_model: type = InviteCode,
    **config: Any,
) -> AsyncIterator[InviteApi]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'invites.db'}",
        connect_args={"timeout": 20},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def get_db() -> AsyncIterator[AsyncSession]:
        async with sessions() as db:
            yield db

    async def get_current_user(
        x_test_user: str = Header(),
        db: AsyncSession = Depends(get_db),
    ) -> User:
        user = await db.get(User, UUID(x_test_user))
        assert user is not None
        return user

    app = FastAPI()
    app.include_router(
        create_invites_router(
            InvitesConfig(
                invite_model=invite_model,
                user_model=User,
                get_db=get_db,
                get_current_user=get_current_user,
                **config,
            )
        )
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
        ) as client:
            yield InviteApi(client=client, sessions=sessions, invite_model=invite_model)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config", "expires_in"),
    [
        ({}, "9999999999d"),
        ({"max_expires_in": None}, "9999999999d"),
        ({"max_expires_in": None}, "9000y"),
    ],
    ids=["beyond-timedelta-under-limit", "beyond-timedelta", "beyond-datetime"],
)
async def test_expiry_too_large_to_represent_is_a_client_error(
    tmp_path: Path,
    config: dict[str, Any],
    expires_in: str,
) -> None:
    async with invite_api(tmp_path, **config) as api:
        asuka = await api.add_user("asuka")

        response = await api.create(asuka, expiresIn=expires_in)

        assert response.status_code == 400
        assert response.json() == {"detail": f"Invalid expires_in: {expires_in}"}
        assert await api.rows() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [{}, {"expiresIn": ""}, {"expiresIn": None}],
    ids=["omitted", "empty", "null"],
)
async def test_invite_without_a_requested_expiry_lasts_seven_days(
    tmp_path: Path,
    body: dict[str, Any],
) -> None:
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")

        await api.assert_lifetime(asuka, timedelta(days=7), **body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config", "lifetime"),
    [
        ({"default_expires_in": "1d"}, timedelta(days=1)),
        ({"default_expires_in": "2y", "max_expires_in": None}, timedelta(days=730)),
        ({"default_expires_in": "never", "max_expires_in": None}, None),
    ],
    ids=["1d", "2y", "never"],
)
async def test_default_expiry_comes_from_the_config(
    tmp_path: Path,
    config: dict[str, Any],
    lifetime: timedelta | None,
) -> None:
    async with invite_api(tmp_path, **config) as api:
        asuka = await api.add_user("asuka")

        await api.assert_lifetime(asuka, lifetime)


@pytest.mark.asyncio
@pytest.mark.parametrize(("expires_in", "days"), [("1d", 1), ("30d", 30)])
async def test_requested_expiry_replaces_the_default(
    tmp_path: Path,
    expires_in: str,
    days: int,
) -> None:
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")

        await api.assert_lifetime(asuka, timedelta(days=days), expiresIn=expires_in)


@pytest.mark.parametrize("default", ["7x", "7 d", "d", "", None, 7])
def test_wiring_refuses_a_default_that_is_not_a_lifetime(default: object) -> None:
    with pytest.raises(ValueError, match="default_expires_in=.* is not a lifetime"):
        build_router(default_expires_in=default)


def test_wiring_refuses_a_default_expiry_the_model_cannot_store() -> None:
    with pytest.raises(
        ValueError,
        match="needs an expires_at column on InviteWithoutExpiry",
    ):
        build_router(InviteWithoutExpiry)


@pytest.mark.asyncio
async def test_model_without_expires_at_serves_invites_once_expiry_is_off(
    tmp_path: Path,
) -> None:
    async with invite_api(
        tmp_path,
        invite_model=InviteWithoutExpiry,
        default_expires_in="never",
        max_expires_in=None,
    ) as api:
        asuka = await api.add_user("asuka")

        omitted = await api.create(asuka)
        never = await api.create(asuka, expiresIn="never")

        assert (omitted.status_code, never.status_code) == (200, 200)
        assert omitted.json()["expires"] is None
        assert never.json()["expires"] is None
        assert len(await api.rows()) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("expires_in", ["1d", "30d"])
async def test_expiry_the_model_cannot_store_is_refused(
    tmp_path: Path,
    expires_in: str,
) -> None:
    async with invite_api(
        tmp_path,
        invite_model=InviteWithoutExpiry,
        default_expires_in="never",
        max_expires_in=None,
    ) as api:
        asuka = await api.add_user("asuka")

        response = await api.create(asuka, expiresIn=expires_in)

        assert response.status_code == 400
        assert response.json() == {
            "detail": "Invites on this server cannot expire; use never"
        }
        assert await api.rows() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("expires_in", ["31d", "1y", "never"])
async def test_expiry_beyond_the_limit_is_refused(
    tmp_path: Path,
    expires_in: str,
) -> None:
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")

        response = await api.create(asuka, expiresIn=expires_in)

        assert response.status_code == 400
        assert response.json() == {"detail": "Invites can last at most 30 days"}
        assert await api.rows() == []


@pytest.mark.asyncio
async def test_the_limit_binds_admins_too(tmp_path: Path) -> None:
    async with invite_api(tmp_path) as api:
        admin = await api.add_user("misaka", is_admin=True)

        never = await api.create(admin, expiresIn="never")
        too_long = await api.create(admin, expiresIn="31d")

        assert (never.status_code, too_long.status_code) == (400, 400)
        assert await api.rows() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "longest", "longest_days", "refused", "label"),
    [
        ("7d", "7d", 7, "8d", "7 days"),
        ("1d", "1d", 1, "2d", "1 day"),
        ("1y", "365d", 365, "366d", "1 year"),
        ("2y", "2y", 730, "731d", "2 years"),
    ],
)
async def test_limit_comes_from_the_config(
    tmp_path: Path,
    limit: str,
    longest: str,
    longest_days: int,
    refused: str,
    label: str,
) -> None:
    async with invite_api(
        tmp_path, default_expires_in="1d", max_expires_in=limit
    ) as api:
        asuka = await api.add_user("asuka")

        await api.assert_lifetime(
            asuka, timedelta(days=longest_days), expiresIn=longest
        )
        response = await api.create(asuka, expiresIn=refused)

        assert response.status_code == 400
        assert response.json() == {"detail": f"Invites can last at most {label}"}
        assert len(await api.rows()) == 1


@pytest.mark.asyncio
async def test_no_limit_allows_long_and_never_expiring_invites(
    tmp_path: Path,
) -> None:
    async with invite_api(tmp_path, max_expires_in=None) as api:
        asuka = await api.add_user("asuka")

        await api.assert_lifetime(asuka, None, expiresIn="never")
        await api.assert_lifetime(asuka, timedelta(days=1825), expiresIn="5y")


@pytest.mark.parametrize("limit", ["30x", "", 30])
def test_wiring_refuses_a_limit_that_is_not_a_lifetime(limit: object) -> None:
    with pytest.raises(ValueError, match="max_expires_in=.* is not a lifetime"):
        build_router(max_expires_in=limit)


def test_wiring_refuses_never_as_a_limit() -> None:
    with pytest.raises(ValueError, match="use None for no limit"):
        build_router(max_expires_in="never")


@pytest.mark.parametrize(
    ("default", "limit"),
    [("31d", "30d"), ("1y", "364d"), ("never", "30d")],
)
def test_wiring_refuses_a_default_beyond_the_limit(default: str, limit: str) -> None:
    with pytest.raises(ValueError, match="is longer than max_expires_in"):
        build_router(default_expires_in=default, max_expires_in=limit)
