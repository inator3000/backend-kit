"""An integer id too large for its column is an unknown id, not a 500.

Any digit string became a Python ``int``, so ``DELETE /tokens/{id}`` and
``DELETE /invites/by-id/{id}`` on an integer-id application bound a number
past 64 bits and the driver failed: any signed-in user got a 500 and an
error-log entry. On PostgreSQL an ``Integer`` column is int4, so the same
happens from 2**31 on.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import bcrypt
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import BigInteger, DateTime, SmallInteger, String
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    AuthUserMixin,
    BrowserSessionConfig,
    CreatedAtMixin,
    IntegerBrowserSessionMixin,
    IntegerPrimaryKeyMixin,
    InviteCodeMixin,
    InvalidEntityId,
    SecurityConfig,
    create_auth_bundle,
    create_backend_dependencies,
    entity_id_parser_for_model,
    integer_foreign_key,
    setup_inator_app,
)


class Base(DeclarativeBase):
    pass


class User(AuthUserMixin, Base):
    __tablename__ = "users"


class BrowserSession(IntegerBrowserSessionMixin, Base):
    __tablename__ = "browser_sessions"


class Invite(InviteCodeMixin, Base):
    __tablename__ = "invite_codes"


class ApiToken(IntegerPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "api_tokens"
    user_id: Mapped[int] = integer_foreign_key("users.id", ondelete="CASCADE")
    name: Mapped[str] = mapped_column(String(128))
    prefix: Mapped[str] = mapped_column(String(8))
    last4: Mapped[str] = mapped_column(String(8))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class Wide(Base):
    __tablename__ = "wide"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)


class Narrow(Base):
    __tablename__ = "narrow"
    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)


ORIGIN = "https://spa.test"


@pytest.mark.asyncio
async def test_an_id_past_64_bits_answers_the_routes_404(tmp_path: Path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'a.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        deps = create_backend_dependencies(
            user_model=User,
            token_model=ApiToken,
            session_factory=sessions,
            security=SecurityConfig(secret="x" * 40),
            browser_session_model=BrowserSession,
        )
        bundle = create_auth_bundle(
            user_model=User,
            invite_model=Invite,
            token_model=ApiToken,
            dependencies=deps,
            token_prefix="t_",
            browser_session=BrowserSessionConfig(
                cookie_path="/api/auth",
                public_origin=ORIGIN,
                session_model=BrowserSession,
            ),
        )
        app = FastAPI()
        setup_inator_app(
            app,
            auth=bundle,
            get_db=deps.get_db,
            invite_model=Invite,
            log_prefix="[t]",
            static_dir="/nonexistent",
        )
        password = "correct horse"
        async with sessions() as db:
            db.add(
                User(
                    username="asuka",
                    password_hash=bcrypt.hashpw(
                        password.encode(), bcrypt.gensalt(rounds=4)
                    ).decode(),
                )
            )
            await db.commit()
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app, raise_app_exceptions=False)
            async with AsyncClient(
                transport=transport,
                base_url="https://api.test",
                headers={"Origin": ORIGIN},
            ) as http:
                login = await http.post(
                    "/api/auth/login", json={"username": "asuka", "password": password}
                )
                auth = {"Authorization": f"Bearer {login.json()['access_token']}"}
                answers = {
                    path: (await http.delete(path, headers=auth)).status_code
                    for path in (
                        f"/api/tokens/{2**63}",
                        "/api/tokens/" + "9" * 40,
                        f"/api/invites/by-id/{2**63}",
                    )
                }
    finally:
        await engine.dispose()
    assert answers == dict.fromkeys(answers, 404)


def test_an_id_is_refused_past_its_columns_width() -> None:
    integer, wide, narrow = (
        entity_id_parser_for_model(m) for m in (ApiToken, Wide, Narrow)
    )
    assert (integer(str(2**31 - 1)), wide(str(2**63 - 1)), narrow(-(2**15))) == (
        2**31 - 1,
        2**63 - 1,
        -(2**15),
    )
    for parse, value in ((integer, 2**31), (wide, str(2**63)), (narrow, "32768")):
        with pytest.raises(InvalidEntityId):
            parse(value)
