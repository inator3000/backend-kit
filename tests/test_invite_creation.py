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
from sqlalchemy import DateTime, String, Uuid, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    InvitesConfig,
    SecurityConfig,
    UUIDv7AuthUserMixin,
    UUIDv7InviteCodeMixin,
    create_auth_bundle,
    create_backend_dependencies,
    create_invites_router,
    make_access_token,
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


class InviteWithoutRevokedAt(Base):
    """An invite table without revoked_at: revoking deletes the row."""

    __tablename__ = "invites_without_revoked_at"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    code: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    created_by_user_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    used_by_user_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class InviteWithoutUsedAt(Base):
    """Not a usable invite table: nothing records that a code was redeemed."""

    __tablename__ = "invites_without_used_at"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    code: Mapped[str] = mapped_column(String(64), unique=True)
    created_by_user_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class BundleApiToken(Base):
    """Only wired, never used: the bundle builds a tokens router beside invites."""

    __tablename__ = "bundle_api_tokens"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    user_id: Mapped[UUID] = mapped_column(Uuid)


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

    async def fill(self, user_id: UUID, count: int, **body: Any) -> list[str]:
        """Create `count` invites that must all succeed; return their codes."""
        codes = []
        for _ in range(count):
            response = await self.create(user_id, **body)
            assert response.status_code == 200, response.text
            codes.append(response.json()["code"])
        return codes

    async def revoke(self, user_id: UUID, code: str) -> None:
        response = await self.client.delete(
            f"/invites/{code}",
            headers={"X-Test-User": str(user_id)},
        )
        assert response.status_code == 200, response.text

    async def set_columns(self, code: str, **values: Any) -> None:
        """Change a stored invite the way redemption or time would."""
        invite = self.invite_model
        async with self.sessions() as db:
            await db.execute(update(invite).where(invite.code == code).values(**values))
            await db.commit()

    async def add_legacy_invites(self, user_id: UUID, count: int) -> None:
        """Rows an older kit left behind: unused and without any expiry."""
        async with self.sessions() as db:
            for index in range(count):
                db.add(
                    self.invite_model(
                        code=f"WI-LEGACY-{index}",
                        created_by_user_id=user_id,
                        expires_at=None,
                    )
                )
            await db.commit()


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
@pytest.mark.parametrize("expires_in", ["9999999999d"])
async def test_expiry_too_large_to_represent_is_a_client_error(
    tmp_path: Path,
    expires_in: str,
) -> None:
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")

        response = await api.create(asuka, expiresIn=expires_in)

        assert response.status_code == 400
        assert response.json() == {"detail": f"Invalid expires_in: {expires_in}"}
        assert await api.rows() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("expires_in", ["0d", "0y", "00d"])
async def test_zero_lifetime_is_refused(tmp_path: Path, expires_in: str) -> None:
    async with invite_api(tmp_path) as api:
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
@pytest.mark.parametrize("days", [1, 30])
async def test_the_lifetime_comes_from_invite_ttl_days(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    days: int,
) -> None:
    monkeypatch.setenv("INVITE_TTL_DAYS", str(days))
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")

        await api.assert_lifetime(asuka, timedelta(days=days))


@pytest.mark.asyncio
@pytest.mark.parametrize(("expires_in", "days"), [("1d", 1), ("6d", 6), ("7d", 7)])
async def test_a_shorter_requested_expiry_is_kept(
    tmp_path: Path,
    expires_in: str,
    days: int,
) -> None:
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")

        await api.assert_lifetime(asuka, timedelta(days=days), expiresIn=expires_in)


# An older UI kit still sends the lifetime its picker offered: anything past
# INVITE_TTL_DAYS, never included, is cut to it, for admins too.
@pytest.mark.asyncio
@pytest.mark.parametrize("expires_in", ["8d", "30d", "1y", "never"])
async def test_a_longer_requested_expiry_is_cut_to_invite_ttl_days(
    tmp_path: Path,
    expires_in: str,
) -> None:
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")
        admin = await api.add_user("misaka", is_admin=True)

        await api.assert_lifetime(asuka, timedelta(days=7), expiresIn=expires_in)
        await api.assert_lifetime(admin, timedelta(days=7), expiresIn=expires_in)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("0", "INVITE_TTL_DAYS must be between 1 and 30, got 0"),
        ("31", "INVITE_TTL_DAYS must be between 1 and 30, got 31"),
        ("-7", "INVITE_TTL_DAYS must be between 1 and 30, got -7"),
        ("seven", "INVITE_TTL_DAYS must be an integer, got 'seven'"),
        ("", "INVITE_TTL_DAYS must be an integer, got ''"),
    ],
)
def test_an_invite_ttl_days_out_of_range_refuses_to_start(
    monkeypatch: pytest.MonkeyPatch, value: str, message: str
) -> None:
    monkeypatch.setenv("INVITE_TTL_DAYS", value)
    with pytest.raises(RuntimeError) as refused:
        build_router()
    assert str(refused.value) == message


@pytest.mark.asyncio
async def test_lifetimes_in_the_config_are_ignored_with_a_warning(tmp_path: Path) -> None:
    with pytest.warns(DeprecationWarning, match="INVITE_TTL_DAYS"):
        async with invite_api(
            tmp_path, default_expires_in="30d", max_expires_in=None
        ) as api:
            asuka = await api.add_user("asuka")

            await api.assert_lifetime(asuka, timedelta(days=7))
            await api.assert_lifetime(asuka, timedelta(days=7), expiresIn="never")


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


CAP_DETAIL = (
    "You already have {count} unused {noun} (limit {cap}). "
    "Revoke one or wait for one to expire."
)


def cap_detail(count: int, cap: int) -> dict[str, str]:
    noun = "invite" if count == 1 else "invites"
    return {"detail": CAP_DETAIL.format(count=count, noun=noun, cap=cap)}


@pytest.mark.asyncio
async def test_creator_at_the_cap_gets_409_and_nothing_is_stored(
    tmp_path: Path,
) -> None:
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")
        await api.fill(asuka, 5)

        response = await api.create(asuka)

        assert response.status_code == 409
        assert response.json() == cap_detail(5, 5)
        assert len(await api.rows()) == 5


@pytest.mark.asyncio
async def test_a_redeemed_invite_frees_its_place(tmp_path: Path) -> None:
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")
        misaka = await api.add_user("misaka")
        codes = await api.fill(asuka, 5)
        await api.set_columns(
            codes[0],
            used_at=datetime.now(timezone.utc),
            used_by_user_id=misaka,
        )

        freed = await api.create(asuka)
        over = await api.create(asuka)

        assert freed.status_code == 200
        assert over.status_code == 409
        assert over.json() == cap_detail(5, 5)


@pytest.mark.asyncio
async def test_a_revoked_invite_frees_its_place(tmp_path: Path) -> None:
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")
        codes = await api.fill(asuka, 5)
        await api.revoke(asuka, codes[0])

        freed = await api.create(asuka)
        over = await api.create(asuka)

        assert freed.status_code == 200
        assert over.status_code == 409
        assert over.json() == cap_detail(5, 5)


@pytest.mark.asyncio
async def test_an_expired_invite_frees_its_place(tmp_path: Path) -> None:
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")
        codes = await api.fill(asuka, 5)
        await api.set_columns(
            codes[0],
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        )

        freed = await api.create(asuka)
        over = await api.create(asuka)

        assert freed.status_code == 200
        assert over.status_code == 409
        assert over.json() == cap_detail(5, 5)


@pytest.mark.asyncio
async def test_never_expiring_invites_from_before_the_cap_count(
    tmp_path: Path,
) -> None:
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")
        await api.add_legacy_invites(asuka, 7)

        response = await api.create(asuka)

        assert response.status_code == 409
        assert response.json() == cap_detail(7, 5)
        assert len(await api.rows()) == 7


@pytest.mark.asyncio
async def test_the_cap_is_per_creator(tmp_path: Path) -> None:
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")
        misaka = await api.add_user("misaka")
        await api.fill(asuka, 5)

        response = await api.create(misaka)

        assert response.status_code == 200


@pytest.mark.asyncio
async def test_the_cap_binds_admins_too(tmp_path: Path) -> None:
    async with invite_api(tmp_path) as api:
        admin = await api.add_user("misaka", is_admin=True)
        await api.fill(admin, 5)

        response = await api.create(admin)

        assert response.status_code == 409
        assert response.json() == cap_detail(5, 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [1, 2])
async def test_the_cap_comes_from_the_config(tmp_path: Path, cap: int) -> None:
    async with invite_api(tmp_path, max_unused_per_user=cap) as api:
        asuka = await api.add_user("asuka")
        await api.fill(asuka, cap)

        response = await api.create(asuka)

        assert response.status_code == 409
        assert response.json() == cap_detail(cap, cap)


@pytest.mark.asyncio
async def test_no_cap_allows_more_unused_invites(tmp_path: Path) -> None:
    async with invite_api(tmp_path, max_unused_per_user=None) as api:
        asuka = await api.add_user("asuka")

        await api.fill(asuka, 7)

        assert len(await api.rows()) == 7


@pytest.mark.asyncio
async def test_the_cap_counts_without_a_revoked_at_column(tmp_path: Path) -> None:
    async with invite_api(tmp_path, invite_model=InviteWithoutRevokedAt) as api:
        asuka = await api.add_user("asuka")
        codes = await api.fill(asuka, 5)

        over = await api.create(asuka)
        await api.revoke(asuka, codes[0])
        freed = await api.create(asuka)

        assert over.status_code == 409
        assert over.json() == cap_detail(5, 5)
        assert freed.status_code == 200
        assert len(await api.rows()) == 5


@pytest.mark.asyncio
async def test_the_cap_counts_without_an_expires_at_column(tmp_path: Path) -> None:
    async with invite_api(
        tmp_path,
        invite_model=InviteWithoutExpiry,
        default_expires_in="never",
        max_expires_in=None,
    ) as api:
        asuka = await api.add_user("asuka")
        codes = await api.fill(asuka, 5)

        over = await api.create(asuka)
        await api.revoke(asuka, codes[0])
        freed = await api.create(asuka)

        assert over.status_code == 409
        assert over.json() == cap_detail(5, 5)
        assert freed.status_code == 200


@pytest.mark.parametrize("cap", [0, -1, True, 2.5, "5"])
def test_wiring_refuses_a_cap_that_is_not_a_positive_integer(cap: object) -> None:
    with pytest.raises(ValueError, match="max_unused_per_user=.* must be a positive"):
        build_router(max_unused_per_user=cap)


def test_wiring_refuses_a_cap_the_model_cannot_count() -> None:
    with pytest.raises(
        ValueError,
        match="counts unused invites by used_at, which InviteWithoutUsedAt",
    ):
        build_router(InviteWithoutUsedAt)


@asynccontextmanager
async def bundle_invite_api(
    tmp_path: Path, **bundle_options: Any
) -> AsyncIterator[
    tuple[AsyncClient, async_sessionmaker[AsyncSession], SecurityConfig]
]:
    """The invites router exactly as create_auth_bundle builds it, JWT auth included."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'bundle.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    security = SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long")
    bundle = create_auth_bundle(
        user_model=User,
        invite_model=InviteCode,
        token_model=BundleApiToken,
        dependencies=create_backend_dependencies(
            user_model=User,
            token_model=BundleApiToken,
            session_factory=sessions,
            security=security,
        ),
        token_prefix="kit_",
        **bundle_options,
    )
    app = FastAPI()
    app.include_router(bundle.invites_router)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
        ) as client:
            yield client, sessions, security
    finally:
        await engine.dispose()


async def bundle_user(
    sessions: async_sessionmaker[AsyncSession],
    security: SecurityConfig,
    username: str,
) -> dict[str, str]:
    async with sessions() as db:
        user = User(username=username, password_hash="unused")
        db.add(user)
        await db.commit()
    return {"Authorization": f"Bearer {make_access_token(security, user.id)}"}


@pytest.mark.asyncio
async def test_auth_bundle_invites_expire_and_are_capped_by_default(
    tmp_path: Path,
) -> None:
    async with bundle_invite_api(tmp_path) as (client, sessions, security):
        asuka = await bundle_user(sessions, security, "asuka")

        before = datetime.now(timezone.utc)
        created = [
            await client.post("/invites", json={}, headers=asuka) for _ in range(5)
        ]
        after = datetime.now(timezone.utc)
        over = await client.post("/invites", json={}, headers=asuka)

        assert [response.status_code for response in created] == [200] * 5
        for response in created:
            expires = expiry(response.json()["expires"])
            assert expires is not None
            assert before + timedelta(days=7) <= expires <= after + timedelta(days=7)
        assert over.status_code == 409
        assert over.json() == cap_detail(5, 5)


@pytest.mark.asyncio
async def test_auth_bundle_forwards_the_cap_and_lasts_invite_ttl_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INVITE_TTL_DAYS", "2")
    with pytest.warns(DeprecationWarning, match="INVITE_TTL_DAYS"):
        async with bundle_invite_api(
            tmp_path,
            invite_default_expires_in="1d",
            invite_max_expires_in=None,
            invite_max_unused_per_user=1,
        ) as (client, sessions, security):
            asuka = await bundle_user(sessions, security, "asuka")

            before = datetime.now(timezone.utc)
            never = await client.post(
                "/invites", json={"expiresIn": "never"}, headers=asuka
            )
            after = datetime.now(timezone.utc)
            over = await client.post("/invites", json={}, headers=asuka)

    assert never.status_code == 200
    expires = expiry(never.json()["expires"])
    assert expires is not None
    assert before + timedelta(days=2) <= expires <= after + timedelta(days=2)
    assert over.status_code == 409
    assert over.json() == cap_detail(1, 1)


@pytest.mark.asyncio
async def test_the_list_says_when_an_invite_was_revoked(tmp_path: Path) -> None:
    # Misaka (item 27): a deleted invite showed in All as "expired today".
    # The list carries revoked_at, so a revoked invite reads as revoked and an
    # expired one deleted afterwards can be told from one revoked in time.
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")
        live, gone = await api.fill(asuka, 2)
        await api.revoke(asuka, gone)
        listed = await api.client.get("/invites", headers={"X-Test-User": str(asuka)})

        rows = {row["code"]: row for row in listed.json()}
        assert rows[gone]["status"] == "revoked"
        revoked_at = datetime.fromisoformat(rows[gone]["revoked_at"])
        assert abs((as_utc(revoked_at) - datetime.now(timezone.utc)).total_seconds()) < 60
        assert rows[live]["status"] == "unused"
        assert rows[live]["revoked_at"] is None
