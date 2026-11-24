"""The installation's VAPID key: created once next to the keyring, private,
kept across restarts, overridden by the environment, never printed or logged,
and an ephemeral key of the process when nothing is provisioned."""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi import FastAPI, Header, HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import DeclarativeBase

from inator_backend_kit.models import IntegerPrimaryKeyMixin
from inator_backend_kit.push import (
    LOCAL_VAPID_SUBJECT,
    IntegerPushSubscriptionMixin,
    ensure_vapid_key_file,
    generate_vapid_keys,
    push_for_installation,
    vapid_config_for_installation,
    vapid_key_path,
)
from inator_backend_kit.push.__main__ import main as push_cli
from inator_backend_kit.testing import asgi_client, sqlite_test_engine

ORIGIN = "https://thing.example.test"


def installation(directory: Path, **extra: str) -> dict[str, str]:
    """The environment of a deployed API: a keyring in ``directory``."""

    return {
        "DATA_ENCRYPTION_KEYRING_FILE": str(directory / "keyring.json"),
        "BROWSER_SESSION_PUBLIC_ORIGIN": ORIGIN,
        **extra,
    }


def stored_key(directory: Path) -> str:
    return (directory / "web-push-vapid.key").read_text(encoding="ascii").strip()


def test_the_first_start_creates_a_private_key_file_beside_the_keyring(tmp_path) -> None:
    environ = installation(tmp_path)

    assert ensure_vapid_key_file(environ) is True

    key_file = tmp_path / "web-push-vapid.key"
    assert vapid_key_path(environ) == key_file
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    # Nothing else is left behind (the temporary file is linked, then removed).
    assert [path.name for path in tmp_path.iterdir()] == ["web-push-vapid.key"]
    config = vapid_config_for_installation(environ)
    assert config.private_key == stored_key(tmp_path)
    assert config.subject == ORIGIN


def test_a_restart_keeps_the_key_it_created(tmp_path) -> None:
    environ = installation(tmp_path)
    ensure_vapid_key_file(environ)
    created = (tmp_path / "web-push-vapid.key").read_bytes()
    first = vapid_config_for_installation(environ).public_key

    assert ensure_vapid_key_file(environ) is False

    assert (tmp_path / "web-push-vapid.key").read_bytes() == created
    assert vapid_config_for_installation(environ).public_key == first


def test_an_existing_key_file_is_used_byte_for_byte(tmp_path) -> None:
    # The file an application wrote before the kit owned the key (no trailing
    # newline here) is the installation's key: subscriptions depend on it.
    private_key, public_key = generate_vapid_keys()
    key_file = tmp_path / "web-push-vapid.key"
    key_file.write_bytes(private_key.encode("ascii"))
    key_file.chmod(0o600)
    environ = installation(tmp_path)

    assert ensure_vapid_key_file(environ) is False

    assert key_file.read_bytes() == private_key.encode("ascii")
    assert vapid_config_for_installation(environ).public_key == public_key


def test_an_explicit_key_file_path_wins_over_the_keyring_directory(tmp_path) -> None:
    elsewhere = tmp_path / "push"
    elsewhere.mkdir()
    environ = installation(tmp_path, WEB_PUSH_VAPID_KEY_FILE=str(elsewhere / "vapid.key"))

    assert ensure_vapid_key_file(environ) is True

    assert (elsewhere / "vapid.key").is_file()
    assert not (tmp_path / "web-push-vapid.key").exists()
    assert vapid_config_for_installation(environ).private_key == (
        (elsewhere / "vapid.key").read_text().strip()
    )


def test_the_environment_overrides_the_key_file(tmp_path) -> None:
    ensure_vapid_key_file(installation(tmp_path))
    on_disk = (tmp_path / "web-push-vapid.key").read_bytes()
    private_key, public_key = generate_vapid_keys()
    environ = installation(
        tmp_path,
        WEB_PUSH_VAPID_PRIVATE_KEY=private_key,
        WEB_PUSH_VAPID_SUBJECT="mailto:ops@example.test",
    )

    assert ensure_vapid_key_file(environ) is False

    config = vapid_config_for_installation(environ)
    assert config.public_key == public_key
    assert config.subject == "mailto:ops@example.test"
    assert (tmp_path / "web-push-vapid.key").read_bytes() == on_disk


def test_a_key_in_the_environment_needs_no_file(tmp_path) -> None:
    private_key, public_key = generate_vapid_keys()
    environ = installation(tmp_path, WEB_PUSH_VAPID_PRIVATE_KEY=private_key)

    assert ensure_vapid_key_file(environ) is False

    assert list(tmp_path.iterdir()) == []
    config = vapid_config_for_installation(environ)
    assert config.public_key == public_key
    assert config.subject == ORIGIN  # the subject still defaults to the origin


def test_the_subject_falls_back_to_a_contact_address_off_https(tmp_path) -> None:
    environ = installation(tmp_path, BROWSER_SESSION_PUBLIC_ORIGIN="http://localhost:5173")
    ensure_vapid_key_file(environ)

    assert vapid_config_for_installation(environ).subject == LOCAL_VAPID_SUBJECT


def test_nothing_prints_or_logs_the_private_key(tmp_path, caplog, capfd) -> None:
    caplog.set_level(logging.DEBUG)
    environ = installation(tmp_path)

    ensure_vapid_key_file(environ)
    ensure_vapid_key_file(environ)
    config = vapid_config_for_installation(environ)
    secret = stored_key(tmp_path)

    captured = capfd.readouterr()
    logged = "\n".join(
        f"{record.getMessage()} {record.args!r} {record.exc_text or ''}" for record in caplog.records
    )
    assert caplog.records  # the creation is logged ...
    assert secret not in logged  # ... without the key
    assert secret not in captured.out + captured.err
    assert secret not in repr(config)


def test_a_malformed_key_file_refuses_to_start_without_quoting_it(tmp_path) -> None:
    (tmp_path / "web-push-vapid.key").write_text("not-a-key-but-secret-looking\n")

    with pytest.raises(RuntimeError) as refused:
        vapid_config_for_installation(installation(tmp_path))

    assert "WEB_PUSH_VAPID_KEY_FILE" in str(refused.value)
    assert "secret-looking" not in str(refused.value)


def test_an_empty_key_file_refuses_to_start(tmp_path, monkeypatch, capsys) -> None:
    # The file exists, so ensure_vapid_key_file never rewrites it: signing
    # with a new key on every start instead would strand every subscription.
    (tmp_path / "web-push-vapid.key").write_text("  \n")
    environ = installation(tmp_path)

    assert ensure_vapid_key_file(environ) is False
    with pytest.raises(RuntimeError, match="WEB_PUSH_VAPID_KEY_FILE.*empty"):
        vapid_config_for_installation(environ)

    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("WEB_PUSH_VAPID_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("WEB_PUSH_VAPID_KEY_FILE", raising=False)
    assert push_cli(["vapid-public-key"]) == 1
    assert capsys.readouterr().out == ""


def test_a_key_path_linking_to_nothing_refuses_to_start(tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / "web-push-vapid.key").symlink_to(tmp_path / "gone")
    environ = installation(tmp_path)

    with pytest.raises(RuntimeError, match="link to nothing"):
        ensure_vapid_key_file(environ)
    with pytest.raises(RuntimeError, match="link to nothing"):
        vapid_config_for_installation(environ)
    assert not (tmp_path / "gone").exists()

    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("WEB_PUSH_VAPID_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("WEB_PUSH_VAPID_KEY_FILE", raising=False)
    assert push_cli(["vapid-public-key"]) == 1
    assert "link to nothing" in capsys.readouterr().err


def test_a_directory_at_the_key_path_refuses_to_start(tmp_path, monkeypatch, capsys) -> None:
    # What Docker leaves when a bind-mounted key file is missing on the host.
    (tmp_path / "web-push-vapid.key").mkdir()
    environ = installation(tmp_path)

    assert ensure_vapid_key_file(environ) is False
    with pytest.raises(RuntimeError, match="cannot be read"):
        vapid_config_for_installation(environ)

    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("WEB_PUSH_VAPID_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("WEB_PUSH_VAPID_KEY_FILE", raising=False)
    assert push_cli(["vapid-public-key"]) == 1
    assert "cannot be read" in capsys.readouterr().err


def test_a_temporary_file_a_killed_start_left_does_not_block_the_next(tmp_path) -> None:
    # A container's API has the same PID on every start.
    for leftover in (f".web-push-vapid.key.{os.getpid()}.tmp", ".web-push-vapid.key-stale.tmp"):
        (tmp_path / leftover).write_text("half")
    environ = installation(tmp_path)

    assert ensure_vapid_key_file(environ) is True

    assert vapid_config_for_installation(environ).private_key == stored_key(tmp_path)
    assert stat.S_IMODE((tmp_path / "web-push-vapid.key").stat().st_mode) == 0o600


def test_without_a_provisioned_key_the_process_signs_with_its_own(tmp_path, caplog) -> None:
    caplog.set_level(logging.WARNING)
    environ = {"BROWSER_SESSION_PUBLIC_ORIGIN": ORIGIN}  # no keyring, no key

    first = vapid_config_for_installation(environ)
    second = vapid_config_for_installation(environ)

    assert first.public_key != second.public_key  # each dies with its process
    assert "No Web Push key is provisioned" in caplog.text
    assert first.private_key not in caplog.text
    assert list(tmp_path.iterdir()) == []


def test_a_missing_key_file_in_a_named_directory_is_ephemeral_too(tmp_path, caplog) -> None:
    # The OpenAPI export runs with the compose environment but no volume.
    caplog.set_level(logging.WARNING)
    environ = installation(tmp_path / "absent")

    config = vapid_config_for_installation(environ)

    assert config.public_key
    assert "No Web Push key is provisioned" in caplog.text
    assert not (tmp_path / "absent").exists()


def test_the_start_stops_when_no_key_file_can_be_made(tmp_path) -> None:
    with pytest.raises(RuntimeError, match="names no file"):
        ensure_vapid_key_file({})
    with pytest.raises(RuntimeError, match="could not be created"):
        ensure_vapid_key_file(installation(tmp_path / "absent"))


def test_the_cli_prints_the_installations_public_key_only(tmp_path, monkeypatch, capsys) -> None:
    for name, value in installation(tmp_path).items():
        monkeypatch.setenv(name, value)
    for name in ("WEB_PUSH_VAPID_PRIVATE_KEY", "WEB_PUSH_VAPID_SUBJECT", "WEB_PUSH_VAPID_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)

    assert push_cli(["vapid-public-key"]) == 1  # nothing provisioned: no key is made
    assert not (tmp_path / "web-push-vapid.key").exists()

    ensure_vapid_key_file()
    capsys.readouterr()
    assert push_cli(["vapid-public-key"]) == 0
    out = capsys.readouterr()

    assert out.out.strip() == vapid_config_for_installation().public_key
    assert stored_key(tmp_path) not in out.out + out.err


# --- the installation's push wiring ------------------------------------------------


class Base(DeclarativeBase):
    pass


class User(Base, IntegerPrimaryKeyMixin):
    __tablename__ = "users"


class PushSubscriptionRow(Base, IntegerPushSubscriptionMixin):
    __tablename__ = "push_subscriptions"


@pytest_asyncio.fixture
async def sessions(tmp_path):
    engine = sqlite_test_engine(tmp_path / "push.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def current_user(x_user: int | None = Header(default=None)):
    if x_user is None:
        raise HTTPException(401, "Not authenticated")
    return type("U", (), {"id": x_user})()


@pytest.mark.asyncio
async def test_the_routes_serve_the_installations_key(tmp_path, sessions) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    environ = installation(secrets)
    ensure_vapid_key_file(environ)
    push = push_for_installation(sessions, PushSubscriptionRow, environ=environ)
    app = FastAPI()
    app.include_router(push.router(current_user, test_body="Cookies are ready."), prefix="/api")

    try:
        async with asgi_client(app, headers={"X-User": "1"}) as client:
            response = await client.get("/api/push/vapid-public-key")
            refused = await client.get("/api/push/vapid-public-key", headers={"X-User": ""})
    finally:
        await push.aclose()

    assert response.status_code == 200
    assert response.json() == {"public_key": vapid_config_for_installation(environ).public_key}
    assert refused.status_code in (401, 422)


@pytest.mark.asyncio
async def test_a_subscription_is_stored_and_reaches_the_sender(tmp_path, sessions) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    environ = installation(secrets)
    ensure_vapid_key_file(environ)
    push = push_for_installation(sessions, PushSubscriptionRow, environ=environ)
    async with sessions() as session, session.begin():
        session.add(User(id=1))
    app = FastAPI()
    app.include_router(push.router(current_user))
    endpoint = "https://fcm.googleapis.com/fcm/send/abc"
    _private, browser_key = generate_vapid_keys()  # any P-256 point will do

    try:
        async with asgi_client(app, headers={"X-User": "1"}) as client:
            subscribed = await client.post(
                "/push/subscribe",
                json={"endpoint": endpoint, "keys": {"p256dh": browser_key, "auth": "AAAAAAAAAAAAAAAAAAAAAA"}},
            )
    finally:
        await push.aclose()

    assert subscribed.status_code == 204
    assert [info.endpoint for info in await push.store.for_user(1)] == [endpoint]
