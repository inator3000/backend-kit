"""``python -m inator_backend_kit.accounts``: accounts from the operator's shell.

The command makes accounts and sets passwords through the application's own
auth wiring. An account it makes signs in like a registered one. The first
account claims the install so the bootstrap code stops working, and a new
password signs the account out everywhere, as a reset does. The password
never travels in argv and is never printed.
"""

from __future__ import annotations

import io
import sys
import types
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from inator_backend_kit.accounts import run

from _admin_deploy import (
    BOOTSTRAP_CODE,
    PASSWORD,
    Deployment,
    client,
    deploy,
    first_admin,
    login,
    register,
    running,
    sqlite_url,
)
from test_password_reset_api_tokens import token_status

NEW_PASSWORD = "a brand new password"
TARGET_MODULE = "accounts_command_target"


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture
def target() -> Iterator[types.ModuleType]:
    """A module the command loads the auth bundle from, as ``app.main:auth``."""

    module = types.ModuleType(TARGET_MODULE)
    sys.modules[TARGET_MODULE] = module
    try:
        yield module
    finally:
        del sys.modules[TARGET_MODULE]


async def accounts(
    deployment: Deployment,
    target: types.ModuleType,
    *argv: str,
    stdin: str | io.StringIO = "",
    ask: Any = None,
) -> tuple[int, str, str]:
    target.auth = deployment.auth
    out, err = io.StringIO(), io.StringIO()
    status = await run(
        [f"{TARGET_MODULE}:auth", *argv],
        stdin=io.StringIO(stdin) if isinstance(stdin, str) else stdin,
        stdout=out,
        stderr=err,
        **({"ask": ask} if ask is not None else {}),
    )
    return status, out.getvalue(), err.getvalue()


async def create(
    deployment: Deployment,
    target: types.ModuleType,
    username: str,
    *extra: str,
    password: str = PASSWORD,
) -> tuple[int, str, str]:
    return await accounts(
        deployment,
        target,
        "create",
        "--username",
        username,
        "--password-stdin",
        *extra,
        stdin=f"{password}\n",
    )


@pytest.mark.asyncio
async def test_the_first_account_signs_in_as_admin_and_the_bootstrap_code_stops_working(
    tmp_path: Path, target: types.ModuleType
) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployment), client(deployment.app) as http:
            status, out, err = await create(deployment, target, "Jordan")
            signed_in = await login(http, "jordan")
            me = await http.get(
                "/api/auth/me",
                headers={"Authorization": f"Bearer {signed_in.json()['access_token']}"},
            )
            with_code = await register(http, "intruder", BOOTSTRAP_CODE)
            mode = (await http.get("/api/auth/registration")).json()["mode"]
    finally:
        await deployment.engine.dispose()

    assert status == 0, err
    assert "jordan" in out and "admin" in out
    assert PASSWORD not in out + err
    assert signed_in.status_code == 200, signed_in.text
    assert me.json()["is_admin"] is True
    assert mode != "bootstrap"
    assert with_code.status_code in (400, 403), with_code.text
    assert with_code.json()["detail"]["code"] != "username_taken"


@pytest.mark.asyncio
async def test_a_later_account_is_admin_only_when_asked_and_list_shows_it(
    tmp_path: Path, target: types.ModuleType
) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with client(deployment.app) as http:
            await first_admin(http)
            plain = await create(deployment, target, "sam")
            admin = await create(deployment, target, "casey", "--admin")
            signed_in = await login(http, "sam")
            listed = await accounts(deployment, target, "list")
    finally:
        await deployment.engine.dispose()

    assert plain[0] == 0 and admin[0] == 0
    assert signed_in.status_code == 200
    rows = [line.split("\t") for line in listed[1].splitlines()]
    assert [(name, flag) for name, flag, _created in rows] == [
        ("jordan", "admin"),
        ("sam", "-"),
        ("casey", "admin"),
    ]


@pytest.mark.asyncio
async def test_a_taken_name_or_a_weak_password_is_refused_with_its_own_status(
    tmp_path: Path, target: types.ModuleType
) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with client(deployment.app) as http:
            await first_admin(http)
            taken = await create(deployment, target, " JORDAN ")
            weak = await create(deployment, target, "sam", password="abc")
            bad_name = await create(deployment, target, "no spaces")
            not_made = await login(http, "sam", "abc")
    finally:
        await deployment.engine.dispose()

    assert taken[0] == 3, taken
    assert weak[0] == 5 and "abc" not in weak[1] + weak[2], weak
    assert bad_name[0] == 5, bad_name
    assert not_made.status_code == 401


@pytest.mark.asyncio
async def test_set_password_changes_sign_in_and_signs_the_account_out_everywhere(
    tmp_path: Path, target: types.ModuleType
) -> None:
    deployment = await deploy(
        sqlite_url(tmp_path), token_revoked_on_password_change=True
    )
    try:
        async with client(deployment.app) as http:
            admin = await first_admin(http)
            token = (
                await http.post("/api/tokens", json={"name": "cli"}, headers=admin)
            ).json()
            status, out, err = await accounts(
                deployment,
                target,
                "set-password",
                "--username",
                "jordan",
                "--password-stdin",
                stdin=f"{NEW_PASSWORD}\r\n",
            )
            old = await login(http, "jordan", PASSWORD)
            new = await login(http, "jordan", NEW_PASSWORD)
            session = await http.get("/api/auth/me", headers=admin)
        token_answer = await token_status(deployment, token["plaintext"])
    finally:
        await deployment.engine.dispose()

    assert status == 0, err
    assert NEW_PASSWORD not in out + err
    assert old.status_code == 401
    assert new.status_code == 200, new.text
    assert session.status_code == 401
    assert token_answer == 401


@pytest.mark.asyncio
async def test_set_password_for_an_unknown_account_changes_nothing(
    tmp_path: Path, target: types.ModuleType
) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with client(deployment.app) as http:
            await first_admin(http)
            status, _out, err = await accounts(
                deployment,
                target,
                "set-password",
                "--username",
                "nobody",
                "--password-stdin",
                stdin=f"{NEW_PASSWORD}\n",
            )
            still = await login(http, "jordan")
    finally:
        await deployment.engine.dispose()

    assert status == 4, err
    assert still.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "argv",
    [
        ["create", "--username", "jordan", "--password", PASSWORD],
        ["create", "--username", "jordan", f"--password={PASSWORD}"],
        ["create", "--username", "jordan", f"--pass={PASSWORD}"],
        ["create", "--username", "jordan", f"--password-stdin={PASSWORD}"],
        ["create", "--username", "jordan", PASSWORD],
        [PASSWORD],
        # Options are never abbreviated: a bare --password is not taken for
        # --password-stdin (which would go on to read stdin), --user is no
        # --username.
        ["create", "--username", "jordan", "--password"],
        ["create", "--user", "jordan", "--password-stdin"],
    ],
)
async def test_a_password_cannot_be_given_as_an_argument(
    tmp_path: Path,
    target: types.ModuleType,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        status, out, err = await accounts(deployment, target, *argv)
        listed = await accounts(deployment, target, "list")
    finally:
        await deployment.engine.dispose()

    assert status == 2
    assert listed[1] == ""
    captured = capsys.readouterr()
    assert PASSWORD not in out + err + captured.out + captured.err


@pytest.mark.asyncio
async def test_on_a_terminal_the_password_is_asked_twice_and_must_match(
    tmp_path: Path, target: types.ModuleType
) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        answers = iter([PASSWORD, PASSWORD + "x"])
        differ = await accounts(
            deployment,
            target,
            "create",
            "--username",
            "jordan",
            stdin=Terminal(),
            ask=lambda _prompt: next(answers),
        )
        prompts: list[str] = []

        def ask(prompt: str) -> str:
            prompts.append(prompt)
            return PASSWORD

        made = await accounts(
            deployment,
            target,
            "create",
            "--username",
            "jordan",
            stdin=Terminal(),
            ask=ask,
        )
        no_terminal = await accounts(deployment, target, "create", "--username", "sam")
        async with client(deployment.app) as http:
            signed_in = await login(http, "jordan")
    finally:
        await deployment.engine.dispose()

    assert differ[0] == 5, differ
    assert made[0] == 0, made
    assert len(prompts) == 2
    assert no_terminal[0] == 2 and "--password-stdin" in no_terminal[2]
    assert signed_in.status_code == 200


@pytest.mark.asyncio
async def test_an_unreachable_database_has_its_own_status(
    tmp_path: Path, target: types.ModuleType
) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    await deployment.engine.dispose()
    unreachable = await deploy(
        f"sqlite+aiosqlite:///{tmp_path / 'missing' / 'app.db'}", create_schema=False
    )
    try:
        status, _out, err = await create(unreachable, target, "jordan")
    finally:
        await unreachable.engine.dispose()

    assert status == 6, err
    assert "database" in err and PASSWORD not in err


class _PasswordSignInOff:
    async def instance_enabled(self, db: Any) -> bool:
        return False


@pytest.mark.asyncio
async def test_create_is_refused_where_password_sign_in_is_off(
    tmp_path: Path, target: types.ModuleType
) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    operator = deployment.auth.accounts
    target.operator = replace(
        operator,
        rules=replace(operator.rules, password_login_policy=_PasswordSignInOff()),
    )
    try:
        out, err = io.StringIO(), io.StringIO()
        status = await run(
            [
                f"{TARGET_MODULE}:operator",
                "create",
                "--username",
                "jordan",
                "--password-stdin",
            ],
            stdin=io.StringIO(f"{PASSWORD}\n"),
            stdout=out,
            stderr=err,
        )
        listed = await accounts(deployment, target, "list")
    finally:
        await deployment.engine.dispose()

    assert status == 1, err.getvalue()
    assert "single sign-on" in err.getvalue()
    assert listed[1] == ""


@pytest.mark.asyncio
async def test_set_password_voids_a_reset_code_issued_before(
    tmp_path: Path, target: types.ModuleType
) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with client(deployment.app) as http:
            admin = await first_admin(http)
            await create(deployment, target, "sam")
            users = (await http.get("/api/admin/users", headers=admin)).json()
            sam = next(user["id"] for user in users if user["username"] == "sam")
            code = (
                await http.post(f"/api/admin/users/{sam}/password-reset", headers=admin)
            ).json()["code"]
            status, _out, err = await accounts(
                deployment,
                target,
                "set-password",
                "--username",
                "sam",
                "--password-stdin",
                stdin=f"{NEW_PASSWORD}\n",
            )
            reset = await http.post(
                "/api/auth/password-reset",
                json={"code": code, "new_password": "yet another password"},
            )
            signed_in = await login(http, "sam", NEW_PASSWORD)
    finally:
        await deployment.engine.dispose()

    assert status == 0, err
    assert reset.status_code == 400
    assert reset.json()["detail"]["code"] == "password_reset_invalid"
    assert signed_in.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(("flags", "answer"), [([], 200), (["--revoke-api-tokens"], 401)])
async def test_set_password_ends_the_api_tokens_only_when_told(
    tmp_path: Path, target: types.ModuleType, flags: list[str], answer: int
) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with client(deployment.app) as http:
            admin = await first_admin(http)
            token = (
                await http.post("/api/tokens", json={"name": "cli"}, headers=admin)
            ).json()
            status, out, err = await accounts(
                deployment,
                target,
                "set-password",
                "--username",
                "jordan",
                "--password-stdin",
                *flags,
                stdin=f"{NEW_PASSWORD}\n",
            )
        token_answer = await token_status(deployment, token["plaintext"])
    finally:
        await deployment.engine.dispose()

    assert status == 0, err
    assert token_answer == answer
    # The operator is told which of the two happened.
    assert ("API tokens are revoked" in out) is (answer == 401)
    assert ("API tokens keep working" in out) is (answer == 200)
