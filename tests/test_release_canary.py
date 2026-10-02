"""``python -m inator_backend_kit.release_canary``: the account a release smoke signs in with.

ci-kit's tagged-release smoke seeds it into the empty database of the stack
it starts from the image under release, then signs in with it. The account
must be one the application's own sign-in accepts, made the way registration
makes one (its registration hook included) but without an invite; seeding
again must change nothing; and an account the canary password does not sign
in to must never be taken over.

The application is wired as in ``test_password_change``.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from inator_backend_kit import (
    SecurityConfig,
    create_auth_bundle,
    create_backend_dependencies,
)
from inator_backend_kit.release_canary import (
    PASSWORD_ENV,
    USERNAME_ENV,
    ReleaseCanary,
    ReleaseCanaryError,
    main,
)
from inator_backend_kit.security import hash_password
from test_password_change import (
    PASSWORD,
    PASSWORD_HASH,
    SECRET,
    ApiToken,
    Base,
    BrowserSession,
    Invite,
    User,
    browser,
    browser_session_config,
    login,
)

CANARY_PASSWORD = "release-canary-password"


async def deploy(tmp_path: Path, *, after_register_fn=None):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'canary.db'}",
        connect_args={"timeout": 20},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    dependencies = create_backend_dependencies(
        user_model=User,
        token_model=ApiToken,
        session_factory=sessions,
        security=SecurityConfig(secret=SECRET),
        browser_session_model=BrowserSession,
    )
    bundle = create_auth_bundle(
        user_model=User,
        invite_model=Invite,
        token_model=ApiToken,
        dependencies=dependencies,
        token_prefix="test_",
        browser_session=browser_session_config(),
        after_register_fn=after_register_fn,
    )
    app = FastAPI()
    app.include_router(bundle.auth_router)
    return SimpleNamespace(app=app, engine=engine, sessions=sessions, bundle=bundle)


async def users(deployment) -> list[tuple[str, str]]:
    async with deployment.sessions() as db:
        rows = await db.execute(select(User.username, User.password_hash))
        return [tuple(row) for row in rows]


@pytest.mark.asyncio
async def test_the_seeded_account_signs_in_through_the_application(tmp_path: Path) -> None:
    registered: list[str] = []

    async def provision(user, db) -> None:
        # The application's registration hook, run in the same transaction.
        registered.append(user.username)

    deployment = await deploy(tmp_path, after_register_fn=provision)
    try:
        seeded = await deployment.bundle.release_canary.seed(" Release-Canary ", CANARY_PASSWORD)

        assert seeded.created is True
        assert registered == ["release-canary"]
        async with browser(deployment.app) as tab:
            response = await login(tab, CANARY_PASSWORD, username="release-canary")
            assert response.status_code == 200
            me = await tab.get(
                "/auth/me",
                headers={"Authorization": f"Bearer {response.json()['access_token']}"},
            )
            assert me.status_code == 200
            assert me.json()["id"] == seeded.user_id
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_seeding_again_changes_nothing(tmp_path: Path) -> None:
    deployment = await deploy(tmp_path)
    try:
        first = await deployment.bundle.release_canary.seed("release-canary", CANARY_PASSWORD)
        before = await users(deployment)

        again = await deployment.bundle.release_canary.seed("RELEASE-CANARY", CANARY_PASSWORD)

        assert again.created is False
        assert again.user_id == first.user_id
        assert await users(deployment) == before
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_an_account_the_canary_password_does_not_open_is_left_alone(
    tmp_path: Path,
) -> None:
    deployment = await deploy(tmp_path)
    try:
        async with deployment.sessions() as db:
            db.add(User(username="release-canary", password_hash=PASSWORD_HASH))
            await db.commit()
        before = await users(deployment)

        with pytest.raises(ReleaseCanaryError, match="nothing was changed") as caught:
            await deployment.bundle.release_canary.seed("release-canary", CANARY_PASSWORD)

        assert CANARY_PASSWORD not in str(caught.value)
        assert await users(deployment) == before
        async with browser(deployment.app) as tab:
            assert (await login(tab, PASSWORD, username="release-canary")).status_code == 200
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rival_password", "outcome"),
    [(CANARY_PASSWORD, "kept"), ("someone-elses-password", "refused")],
)
async def test_an_account_made_meanwhile_is_judged_like_any_existing_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rival_password: str, outcome: str
) -> None:
    """Another seed or a registration takes the name between lookup and insert."""
    deployment = await deploy(tmp_path)
    create = ReleaseCanary._create

    async def create_after_a_rival(self, normalized: str, password_hash: str):
        async with deployment.sessions() as db:
            db.add(User(username=normalized, password_hash=hash_password(rival_password)))
            await db.commit()
        return await create(self, normalized, password_hash)

    monkeypatch.setattr(ReleaseCanary, "_create", create_after_a_rival)
    try:
        if outcome == "kept":
            seeded = await deployment.bundle.release_canary.seed("release-canary", CANARY_PASSWORD)
            assert seeded.created is False
        else:
            with pytest.raises(ReleaseCanaryError, match="nothing was changed"):
                await deployment.bundle.release_canary.seed("release-canary", CANARY_PASSWORD)
        assert len(await users(deployment)) == 1
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_two_accounts_answering_to_the_name_are_refused(tmp_path: Path) -> None:
    deployment = await deploy(tmp_path)
    try:
        async with deployment.sessions() as db:
            for username in ("release-canary", "Release-Canary"):
                db.add(User(username=username, password_hash=hash_password(CANARY_PASSWORD)))
            await db.commit()
        before = await users(deployment)

        with pytest.raises(ReleaseCanaryError, match="more than one account"):
            await deployment.bundle.release_canary.seed("release-canary", CANARY_PASSWORD)

        assert await users(deployment) == before
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_a_failing_registration_hook_leaves_no_account(tmp_path: Path) -> None:
    async def provision(user, db) -> None:
        raise RuntimeError("workspace provisioning failed")

    deployment = await deploy(tmp_path, after_register_fn=provision)
    try:
        with pytest.raises(RuntimeError, match="workspace provisioning failed"):
            await deployment.bundle.release_canary.seed("release-canary", CANARY_PASSWORD)

        assert await users(deployment) == []
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_registration_rules_apply_to_the_canary(tmp_path: Path) -> None:
    deployment = await deploy(tmp_path)
    try:
        for username, password, message in (
            ("../canary", CANARY_PASSWORD, USERNAME_ENV),
            ("release-canary", "short", PASSWORD_ENV),
        ):
            with pytest.raises(ReleaseCanaryError, match=message):
                await deployment.bundle.release_canary.seed(username, password)
        assert await users(deployment) == []
    finally:
        await deployment.engine.dispose()


def test_the_command_seeds_through_the_named_bundle_and_prints_no_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    deployment = asyncio.run(deploy(tmp_path))
    monkeypatch.setitem(sys.modules, "canary_fixture_app", SimpleNamespace(auth=deployment.bundle))
    monkeypatch.setenv(USERNAME_ENV, "release-canary")

    monkeypatch.delenv(PASSWORD_ENV, raising=False)
    assert main(["canary_fixture_app:auth"]) == 1
    assert PASSWORD_ENV in capsys.readouterr().err

    monkeypatch.setenv(PASSWORD_ENV, CANARY_PASSWORD)
    assert main(["canary_fixture_app:missing"]) == 1
    capsys.readouterr()

    assert main(["canary_fixture_app:auth"]) == 0
    printed = capsys.readouterr().out
    assert '"created": true' in printed
    assert CANARY_PASSWORD not in printed

    async def count() -> int:
        async with deployment.sessions() as db:
            return await db.scalar(select(func.count()).select_from(User))

    assert asyncio.run(count()) == 1
    asyncio.run(deployment.engine.dispose())


def test_python_dash_m_seeds_the_account_of_the_named_application(tmp_path: Path) -> None:
    """The command exactly as the release smoke runs it, in a fresh process."""
    deployment = asyncio.run(deploy(tmp_path))
    asyncio.run(deployment.engine.dispose())
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'canary.db'}"
    (tmp_path / "canary_cli_app.py").write_text(
        "from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine\n"
        "from inator_backend_kit import (\n"
        "    SecurityConfig, create_auth_bundle, create_backend_dependencies,\n"
        ")\n"
        "from test_password_change import (\n"
        "    SECRET, ApiToken, BrowserSession, Invite, User, browser_session_config,\n"
        ")\n"
        f"engine = create_async_engine({database_url!r})\n"
        "dependencies = create_backend_dependencies(\n"
        "    user_model=User, token_model=ApiToken,\n"
        "    session_factory=async_sessionmaker(engine, expire_on_commit=False),\n"
        "    security=SecurityConfig(secret=SECRET), browser_session_model=BrowserSession,\n"
        ")\n"
        "auth = create_auth_bundle(\n"
        "    user_model=User, invite_model=Invite, token_model=ApiToken,\n"
        "    dependencies=dependencies, token_prefix='test_',\n"
        "    browser_session=browser_session_config(),\n"
        ")\n"
    )
    environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(tmp_path), str(Path(__file__).parent)]),
        USERNAME_ENV: "release-canary",
        PASSWORD_ENV: CANARY_PASSWORD,
    }

    runs = [
        subprocess.run(
            [sys.executable, "-m", "inator_backend_kit.release_canary", "canary_cli_app:auth"],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )
        for _ in range(2)
    ]

    assert [run.returncode for run in runs] == [0, 0], [run.stderr for run in runs]
    assert '"created": true' in runs[0].stdout
    assert '"created": false' in runs[1].stdout
    assert all(CANARY_PASSWORD not in run.stdout + run.stderr for run in runs)


def test_dependencies_assembled_by_hand_offer_no_canary() -> None:
    bundle = SimpleNamespace(release_canary=None)
    sys.modules["canary_fixture_hand_built"] = SimpleNamespace(auth=bundle)
    try:
        assert main(["canary_fixture_hand_built:auth"]) == 1
    finally:
        del sys.modules["canary_fixture_hand_built"]
