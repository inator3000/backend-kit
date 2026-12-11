"""The bootstrap invite: expiry, re-seeding, and the operator's way to read it.

K1-P3-7: the startup invite lived until used and its code went to the
container's stdout, where shipped and shared logs keep it. It now expires
after 7 days by default, an install nobody entered gets a fresh one on its
next start, and the operator prints the code from the database instead.
"""

from __future__ import annotations

import asyncio
import shlex
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi import APIRouter, FastAPI
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from inator_backend_kit import (
    AuthBundle,
    UUIDv7AuthUserMixin,
    UUIDv7InviteCodeMixin,
    ensure_first_invite,
    setup_inator_app,
)
from inator_backend_kit.accounts import AccountOperator
from inator_backend_kit._account_rules import AccountRules
from inator_backend_kit.bootstrap_invite import main, read_bootstrap_invite
from inator_backend_kit.datetimes import as_utc


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, Base):
    __tablename__ = "users"


class InviteCode(UUIDv7InviteCodeMixin, Base):
    __tablename__ = "invite_codes"


@pytest_asyncio.fixture
async def database(tmp_path: Path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'app.db'}"
    engine = create_async_engine(url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    yield url, sessions
    await engine.dispose()


async def _invites(sessions) -> list[InviteCode]:
    async with sessions() as db:
        return list((await db.execute(select(InviteCode))).scalars())


async def _seed(sessions, **options) -> str | None:
    async with sessions() as db:
        return await ensure_first_invite(db, InviteCode, log_prefix="[test]", **options)


@pytest.mark.asyncio
async def test_the_code_expires_in_7_days_and_is_never_printed(database, capsys) -> None:
    _url, sessions = database
    code = await _seed(sessions)

    [invite] = await _invites(sessions)
    assert invite.code == code
    assert invite.created_by_user_id is None
    lifetime = as_utc(invite.expires_at) - datetime.now(timezone.utc)
    assert timedelta(days=7) - timedelta(minutes=1) < lifetime <= timedelta(days=7)
    output = capsys.readouterr()
    assert code not in output.out + output.err


@pytest.mark.asyncio
async def test_the_logged_command_prints_the_code_where_bare_python_lacks_the_kit(
    database, capsys, tmp_path
) -> None:
    # An app image keeps the kit in a venv that is not on PATH, and
    # `docker compose exec` skips the entrypoint: a bare `python` there is
    # the base interpreter, which cannot import the kit.
    url, sessions = database
    code = await _seed(sessions)
    hint = capsys.readouterr().out.split("Print it in the app container with: ", 1)[1]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    bare_python = bin_dir / "python"
    bare_python.write_text(
        "#!/bin/sh\necho \"No module named 'inator_backend_kit'\" >&2\nexit 1\n"
    )
    bare_python.chmod(0o755)

    completed = await asyncio.to_thread(
        subprocess.run,
        shlex.split(hint),
        env={"PATH": str(bin_dir), "DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == f"{code}\n"


@pytest.mark.asyncio
async def test_never_keeps_it_until_used(database) -> None:
    _url, sessions = database
    await _seed(sessions, expires_in="never")
    [invite] = await _invites(sessions)
    assert invite.expires_at is None


@pytest.mark.asyncio
async def test_a_redeemable_invite_is_not_doubled(database) -> None:
    _url, sessions = database
    assert await _seed(sessions) is not None
    assert await _seed(sessions) is None
    assert len(await _invites(sessions)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("column", ["expires_at", "revoked_at"])
async def test_an_install_nobody_entered_gets_a_fresh_one(database, column) -> None:
    # Without this, an install not set up within 7 days could never be entered.
    _url, sessions = database
    first = await _seed(sessions)
    async with sessions() as db:
        await db.execute(
            update(InviteCode).values(
                {column: datetime.now(timezone.utc) - timedelta(seconds=1)}
            )
        )
        await db.commit()
    second = await _seed(sessions)
    assert second is not None and second != first
    assert len(await _invites(sessions)) == 2


@pytest.mark.asyncio
async def test_once_an_invite_was_redeemed_none_is_seeded_again(database) -> None:
    _url, sessions = database
    await _seed(sessions)
    past = datetime.now(timezone.utc) - timedelta(days=1)
    async with sessions() as db:
        await db.execute(update(InviteCode).values(used_at=past, expires_at=past))
        await db.commit()
    assert await _seed(sessions) is None
    assert len(await _invites(sessions)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["", "0d", "7", "7h", "999999999d", None])
async def test_a_lifetime_that_is_not_one_is_refused_before_any_write(database, value) -> None:
    _url, sessions = database
    with pytest.raises(ValueError):
        await _seed(sessions, expires_in=value)
    assert await _invites(sessions) == []


def test_setup_refuses_a_bad_lifetime_when_wiring() -> None:
    async def get_db():
        yield None

    router = APIRouter()
    with pytest.raises(ValueError):
        setup_inator_app(
            FastAPI(),
            auth=AuthBundle(router, router, router),
            get_db=get_db,
            invite_model=InviteCode,
            log_prefix="[test]",
            bootstrap_invite_expires_in="0d",
        )


@pytest.mark.asyncio
async def test_the_operator_reads_the_redeemable_bootstrap_invite(database) -> None:
    # Each other row is newer than the expected one, or inserted before it, so
    # exactly one filter (or the newest-first order) keeps it out.
    url, sessions = database
    now = datetime.now(timezone.utc)
    later = now + timedelta(minutes=1)
    expires = now + timedelta(days=7)
    async with sessions() as db:
        creator = User(username="admin", password_hash="x")
        db.add(creator)
        await db.flush()
        db.add(InviteCode(code="older", created_at=now - timedelta(hours=2), expires_at=expires))
        await db.flush()
        db.add(InviteCode(code="bootstrap", created_at=now - timedelta(hours=1), expires_at=expires))
        db.add_all(
            [
                InviteCode(code="user-made", created_at=later, created_by_user_id=creator.id),
                InviteCode(code="revoked", created_at=later, revoked_at=now),
                InviteCode(code="used", created_at=later, used_at=now),
                InviteCode(code="expired", created_at=later, expires_at=now),
            ]
        )
        await db.commit()

    invite = await read_bootstrap_invite(url)
    assert invite is not None and invite.code == "bootstrap"
    assert invite.expires_at is not None and invite.expires_at > now


@pytest.mark.asyncio
async def test_the_command_prints_the_code_alone_on_stdout(
    database, monkeypatch, capsys
) -> None:
    url, sessions = database
    code = await _seed(sessions)
    capsys.readouterr()
    monkeypatch.setenv("DATABASE_URL", url)

    assert await asyncio.to_thread(main, []) == 0
    output = capsys.readouterr()
    assert output.out == f"{code}\n"
    assert "expires" in output.err


@pytest.mark.asyncio
async def test_the_command_fails_once_the_invite_was_used(database, capsys) -> None:
    url, sessions = database
    await _seed(sessions)
    async with sessions() as db:
        await db.execute(update(InviteCode).values(used_at=func.now()))
        await db.commit()
    capsys.readouterr()
    assert await asyncio.to_thread(main, ["--database-url", url]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "restart the app" in output.err


def test_its_usage_names_a_command_that_runs_in_the_app_image(capsys, monkeypatch) -> None:
    monkeypatch.setenv("PYTHON_COLORS", "0")  # argparse 3.14 colours on FORCE_COLOR etc.
    with pytest.raises(SystemExit):
        main(["--help"])
    usage = capsys.readouterr().out
    assert usage.startswith(
        f"usage: {shlex.quote(sys.executable)} -m inator_backend_kit.bootstrap_invite"
    )


def test_the_command_needs_a_database_url(monkeypatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(SystemExit) as raised:
        main([])
    assert raised.value.code == 2


@pytest.mark.asyncio
async def test_a_first_account_made_from_the_command_line_spends_the_invite(database) -> None:
    url, sessions = database
    await _seed(sessions)
    operator = AccountOperator(
        rules=AccountRules(user_model=User), session_factory=sessions, invite_model=InviteCode
    )

    await operator.create("jordan", "correct horse battery")

    assert await read_bootstrap_invite(url) is None
