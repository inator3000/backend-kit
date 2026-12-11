"""The first account registers with BOOTSTRAP_CODE and becomes the admin."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest
from sqlalchemy import func, select

from inator_backend_kit import (
    BootstrapCodeInvalid,
    BootstrapCodeRequired,
    bootstrap_from_env,
)

from _admin_deploy import (
    BOOTSTRAP_CODE,
    User,
    bearer,
    client,
    deploy,
    first_admin,
    register,
    running,
    sqlite_url,
)


def test_an_unset_or_blank_variable_is_no_code() -> None:
    assert bootstrap_from_env({}).code is None
    assert bootstrap_from_env({"BOOTSTRAP_CODE": "  "}).code is None
    assert bootstrap_from_env({"BOOTSTRAP_CODE": " abc "}).code == "abc"
    assert "abc" not in repr(bootstrap_from_env({"BOOTSTRAP_CODE": "abc"}))


@pytest.mark.asyncio
async def test_a_code_of_the_longest_accepted_length_registers_the_first_account(
    tmp_path: Path,
) -> None:
    longest = "k" * 64
    deployment = await deploy(
        sqlite_url(tmp_path),
        bootstrap_code=bootstrap_from_env({"BOOTSTRAP_CODE": longest}).code,
    )
    try:
        async with running(deployment), client(deployment.app) as http:
            response = await register(http, "jordan", longest)
    finally:
        await deployment.engine.dispose()

    assert response.status_code == 200, response.text


def test_a_code_registration_cannot_carry_is_refused_without_echoing_it() -> None:
    # One character beyond what the register request accepts: no first
    # account could ever be made with it, so the install must not start.
    too_long = "k" * 64 + "z"

    with pytest.raises(BootstrapCodeInvalid) as refused:
        bootstrap_from_env({"BOOTSTRAP_CODE": too_long})

    assert "64" in str(refused.value)
    assert too_long not in str(refused.value)
    assert "kkkk" not in str(refused.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [None, ""])
async def test_an_install_without_users_or_code_refuses_to_start(
    tmp_path: Path, code: str | None
) -> None:
    deployment = await deploy(sqlite_url(tmp_path), bootstrap_code=code)
    try:
        with pytest.raises(BootstrapCodeRequired, match="no users yet: set BOOTSTRAP_CODE"):
            async with running(deployment):
                pass
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["z", "qx7", "k" * 15])
async def test_an_unclaimed_install_refuses_a_code_too_short_to_stand_guessing(
    tmp_path: Path, code: str
) -> None:
    deployment = await deploy(sqlite_url(tmp_path), bootstrap_code=code)
    try:
        with pytest.raises(BootstrapCodeInvalid) as refused:
            async with running(deployment):
                pass
        # Where the startup check does not run, the code still opens nothing.
        async with client(deployment.app) as http:
            response = await register(http, "jordan", code)
    finally:
        await deployment.engine.dispose()

    assert "16" in str(refused.value)
    assert code not in str(refused.value)
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "bootstrap_code_invalid"


@pytest.mark.asyncio
async def test_a_short_code_left_behind_once_users_exist_does_not_stop_the_start(
    tmp_path: Path,
) -> None:
    url = sqlite_url(tmp_path)
    first = await deploy(url)
    try:
        async with running(first), client(first.app) as http:
            await first_admin(http)
    finally:
        await first.engine.dispose()

    later = await deploy(url, bootstrap_code="1", create_schema=False)
    try:
        async with running(later), client(later.app) as http:
            health = await http.get("/api/auth/registration")
    finally:
        await later.engine.dispose()

    assert health.json()["mode"] == "invite"


@pytest.mark.asyncio
async def test_the_first_account_is_the_admin_and_later_ones_are_not(
    tmp_path: Path,
) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployment), client(deployment.app) as http:
            wrong = await register(http, "jordan", "not-the-code")
            no_code = await register(http, "jordan")
            mode = (await http.get("/api/auth/registration")).json()
            admin = await first_admin(http)
            me = await http.get("/api/auth/me", headers=admin)
            code = (await http.post("/api/invites", json={}, headers=admin)).json()["code"]
            async with client(deployment.app, "203.0.113.30") as guest:
                second = await register(guest, "sam", code)
                second_me = await guest.get("/api/auth/me", headers=bearer(second))

        assert wrong.status_code == 400
        assert wrong.json()["detail"]["code"] == "bootstrap_code_invalid"
        assert no_code.status_code == 400
        assert mode == {"mode": "bootstrap", "invite_code_prefix": "THING"}
        assert me.json()["is_admin"] is True
        assert second_me.json()["is_admin"] is False
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_the_code_is_ignored_once_a_user_exists(tmp_path: Path) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployment), client(deployment.app) as http:
            await first_admin(http)
            async with client(deployment.app, "203.0.113.31") as guest:
                reused = await register(guest, "sam", BOOTSTRAP_CODE)
                mode = (await guest.get("/api/auth/registration")).json()["mode"]

        assert reused.status_code == 400
        assert reused.json()["detail"]["code"] == "invite_code_invalid"
        assert mode == "invite"
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_two_first_registrations_at_once_make_one_admin(tmp_path: Path) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployment):
            clients = [client(deployment.app, f"203.0.113.{40 + n}") for n in range(4)]
            try:
                responses = await asyncio.gather(
                    *(
                        register(http, f"first{n}", BOOTSTRAP_CODE)
                        for n, http in enumerate(clients)
                    )
                )
            finally:
                for http in clients:
                    await http.aclose()
        async with deployment.sessions() as db:
            users = (await db.execute(select(func.count()).select_from(User))).scalar_one()
            admins = (
                await db.execute(
                    select(func.count()).select_from(User).where(User.is_admin.is_(True))
                )
            ).scalar_one()

        statuses = sorted(response.status_code for response in responses)
        assert statuses.count(200) == 1, [r.text for r in responses]
        assert (users, admins) == (1, 1)
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_neither_the_code_nor_a_link_reaches_the_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    url = sqlite_url(tmp_path)
    empty = await deploy(url, bootstrap_code=None)
    try:
        with pytest.raises(BootstrapCodeRequired) as refused:
            async with running(empty):
                pass
    finally:
        await empty.engine.dispose()

    deployment = await deploy(url, create_schema=False)
    try:
        async with running(deployment), client(deployment.app) as http:
            await register(http, "jordan", BOOTSTRAP_CODE[:-1])
            await first_admin(http)
    finally:
        await deployment.engine.dispose()

    # Users exist and the code is still set: one warning, without the value.
    restarted = await deploy(url, create_schema=False)
    try:
        async with running(restarted):
            pass
    finally:
        await restarted.engine.dispose()

    printed = capsys.readouterr()
    everything = "\n".join(
        [caplog.text, printed.out, printed.err, str(refused.value)]
    )
    assert BOOTSTRAP_CODE not in everything
    assert BOOTSTRAP_CODE[:-1] not in everything
    warnings = [
        record for record in caplog.records if "BOOTSTRAP_CODE is set" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
