"""The OpenAPI document lists what the kit's own routes answer when they refuse.

The sign-in, token and invite routes refuse inside their handlers: a wrong
password, a spent rate limit, an unknown invite. An application cannot add
``responses=`` to routes it does not declare, so the kit has to publish them.

Each case sends a real request that a kit route refuses, through an
application built with ``setup_inator_app``, then requires the served
document to describe that answer: its status on that operation, a body the
answer fits (its ``detail.code`` in the published enum), and ``Retry-After``
on a 429.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from inator_backend_kit import (
    AuthConfig,
    BrowserSessionConfig,
    SecurityConfig,
    create_auth_bundle,
    create_auth_router,
    create_backend_dependencies,
)
from inator_backend_kit.app import setup_inator_app
from inator_backend_kit.wiring import AuthBundle
from test_password_change import (
    API_TOKEN,
    NEW_PASSWORD,
    ORIGIN,
    PASSWORD,
    PASSWORD_HASH,
    SECRET,
    ApiToken,
    Base,
    BrowserSession,
    Deployment,
    Invite,
    UpdateMe,
    User,
    add_api_token,
    add_user,
)


def _browser_session_config() -> BrowserSessionConfig:
    return BrowserSessionConfig(
        cookie_path="/api/auth",
        public_origin=ORIGIN,
        session_model=BrowserSession,
    )


async def _deploy(
    tmp_path: Path,
    *,
    browser_sessions: bool = True,
    api_tokens_on_auth_routes: bool = False,
    **bundle_options: Any,
) -> Deployment:
    tmp_path.mkdir(exist_ok=True)
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'refusals.db'}",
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
        browser_session_model=BrowserSession if browser_sessions else None,
    )
    if api_tokens_on_auth_routes:
        # An application may give the auth router its JWT-or-API-token
        # dependency; the bundle never does.
        empty = APIRouter()
        bundle = AuthBundle(
            create_auth_router(
                AuthConfig(
                    user_model=User,
                    get_db=dependencies.get_db,
                    get_current_user=dependencies.get_current_user,
                    security=dependencies.security,
                    user_out_fn=lambda user: {"id": str(user.id)},
                    update_me_schema=UpdateMe,
                    apply_update_fn=lambda _user, _payload: None,
                    browser_session=_browser_session_config(),
                )
            ),
            empty,
            empty,
        )
    else:
        bundle = create_auth_bundle(
            user_model=User,
            invite_model=Invite,
            token_model=ApiToken,
            dependencies=dependencies,
            token_prefix="test_",
            browser_session=_browser_session_config() if browser_sessions else None,
            **bundle_options,
        )
    app = FastAPI()
    setup_inator_app(
        app,
        auth=bundle,
        get_db=dependencies.get_db,
        invite_model=Invite,
        log_prefix="[test]",
        static_dir="/nonexistent-static-root",
    )
    return Deployment(
        app=app, engine=engine, sessions=sessions, dependencies=dependencies
    )


def _client(deployment: Deployment, *, origin: str | None = ORIGIN) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=deployment.app),
        base_url="https://api.test",
        headers={"Origin": origin} if origin else {},
    )


async def _sign_in(client: AsyncClient) -> dict[str, str]:
    answer = await client.post(
        "/api/auth/login", json={"username": "casey", "password": PASSWORD}
    )
    assert answer.status_code == 200, answer.text
    return {"Authorization": f"Bearer {answer.json()['access_token']}"}


_Provoke = Callable[[Deployment], Awaitable[Response]]


@dataclass(frozen=True)
class _Refusal:
    """One refusal: the operation, the request that provokes it, the answer."""

    method: str
    path: str
    status: int
    provoke: _Provoke
    code: str | None = None
    deployment: dict[str, Any] = field(default_factory=dict)


async def _login_with_a_wrong_password(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        return await tab.post(
            "/api/auth/login", json={"username": "casey", "password": "a wrong guess"}
        )


async def _login_from_another_origin(deployment: Deployment) -> Response:
    async with _client(deployment, origin="https://elsewhere.test") as tab:
        return await tab.post(
            "/api/auth/login", json={"username": "casey", "password": PASSWORD}
        )


async def _login_twice(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        await _sign_in(tab)
        return await tab.post(
            "/api/auth/login", json={"username": "casey", "password": PASSWORD}
        )


def _registration() -> dict[str, str]:
    return {"username": "sam", "password": PASSWORD, "invite_code": "NOPE-NOPE-NOPE"}


async def _register_with_an_unknown_invite(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        return await tab.post("/api/auth/register", json=_registration())


async def _register_twice(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        await tab.post("/api/auth/register", json=_registration())
        return await tab.post("/api/auth/register", json=_registration())


async def _register_a_taken_username(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        invite = (
            await tab.post("/api/invites", json={}, headers=await _sign_in(tab))
        ).json()
        return await tab.post(
            "/api/auth/register",
            json={"username": " Casey ", "password": PASSWORD, "invite_code": invite["code"]},
        )


async def _register_an_unusable_username(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        return await tab.post(
            "/api/auth/register", json={**_registration(), "username": "-sam-"}
        )


async def _register_a_short_password(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        return await tab.post(
            "/api/auth/register", json={**_registration(), "password": "abc"}
        )


async def _refresh_without_a_session(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        return await tab.post("/api/auth/refresh")


async def _refresh_twice(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        await _sign_in(tab)
        assert (await tab.post("/api/auth/refresh")).status_code == 200
        return await tab.post("/api/auth/refresh")


async def _refresh_with_a_forged_token(deployment: Deployment) -> Response:
    async with _client(deployment) as script:
        return await script.post(
            "/api/auth/refresh", json={"refresh_token": "not-a-token"}
        )


async def _refresh_with_a_forged_token_twice(deployment: Deployment) -> Response:
    await _refresh_with_a_forged_token(deployment)
    return await _refresh_with_a_forged_token(deployment)


async def _log_out_from_another_origin(deployment: Deployment) -> Response:
    async with _client(deployment, origin="https://elsewhere.test") as tab:
        return await tab.post("/api/auth/logout")


async def _revoke_all_from_another_origin(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        signed_in = await _sign_in(tab)
    async with _client(deployment, origin="https://elsewhere.test") as tab:
        return await tab.post("/api/auth/revoke-all", headers=signed_in)


def _password_change(current: str = PASSWORD, new: str = NEW_PASSWORD) -> dict[str, str]:
    return {"current_password": current, "new_password": new}


async def _change_password_with_a_wrong_one(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        return await tab.post(
            "/api/auth/password",
            json=_password_change(current="a wrong guess"),
            headers=await _sign_in(tab),
        )


async def _change_password_to_a_short_one(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        return await tab.post(
            "/api/auth/password",
            json=_password_change(new="short"),
            headers=await _sign_in(tab),
        )


async def _change_password_after_the_budget(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        return await tab.post(
            "/api/auth/password",
            json=_password_change(),
            headers=await _sign_in(tab),
        )


async def _change_password_with_an_api_token(deployment: Deployment) -> Response:
    async with deployment.sessions() as db:
        user_id = (await db.execute(User.__table__.select())).first().id
    await add_api_token(deployment, user_id)
    async with _client(deployment) as script:
        return await script.post(
            "/api/auth/password",
            json=_password_change(),
            headers={"X-API-Token": API_TOKEN},
        )


async def _change_password_from_another_origin(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        signed_in = await _sign_in(tab)
    async with _client(deployment, origin="https://elsewhere.test") as tab:
        return await tab.post(
            "/api/auth/password", json=_password_change(), headers=signed_in
        )


async def _sessions_with_an_api_token(method: str, path: str, deployment: Deployment) -> Response:
    async with deployment.sessions() as db:
        user_id = (await db.execute(User.__table__.select())).first().id
    await add_api_token(deployment, user_id)
    async with _client(deployment) as script:
        return await script.request(method, path, headers={"X-API-Token": API_TOKEN})


async def _list_sessions_with_an_api_token(deployment: Deployment) -> Response:
    return await _sessions_with_an_api_token("GET", "/api/auth/sessions", deployment)


async def _sign_out_others_with_an_api_token(deployment: Deployment) -> Response:
    return await _sessions_with_an_api_token(
        "POST", "/api/auth/sessions/revoke-others", deployment
    )


async def _sign_out_a_session_with_an_api_token(deployment: Deployment) -> Response:
    return await _sessions_with_an_api_token(
        "DELETE", "/api/auth/sessions/0199a000-0000-7000-8000-000000000001", deployment
    )


async def _sign_out_a_session_twice(deployment: Deployment) -> Response:
    async with _client(deployment) as laptop, _client(deployment) as phone:
        signed_in = await _sign_in(laptop)
        await _sign_in(phone)
        listed = (await laptop.get("/api/auth/sessions", headers=signed_in)).json()
        other = next(one for one in listed if not one["current"])
        path = f"/api/auth/sessions/{other['id']}"
        assert (await laptop.delete(path, headers=signed_in)).status_code == 200
        return await laptop.delete(path, headers=signed_in)


async def _sign_out_a_session_from_another_origin(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        signed_in = await _sign_in(tab)
        (this,) = (await tab.get("/api/auth/sessions", headers=signed_in)).json()
    async with _client(deployment, origin="https://elsewhere.test") as tab:
        return await tab.delete(f"/api/auth/sessions/{this['id']}", headers=signed_in)


async def _sign_out_others_from_another_origin(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        signed_in = await _sign_in(tab)
    async with _client(deployment, origin="https://elsewhere.test") as tab:
        return await tab.post("/api/auth/sessions/revoke-others", headers=signed_in)


async def _update_the_profile_after_the_budget(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        return await tab.patch(
            "/api/auth/me", json={"locale": "uk"}, headers=await _sign_in(tab)
        )


async def _take_another_accounts_email(deployment: Deployment) -> Response:
    async with deployment.sessions() as db:
        db.add(User(username="sam", password_hash=PASSWORD_HASH, email="sam@example.test"))
        await db.commit()
    async with _client(deployment) as tab:
        return await tab.patch(
            "/api/auth/me", json={"email": "sam@example.test"}, headers=await _sign_in(tab)
        )


async def _change_password_and_revoke_tokens_the_server_has_none_of(
    deployment: Deployment,
) -> Response:
    async with _client(deployment) as tab:
        return await tab.post(
            "/api/auth/password",
            json={**_password_change(), "revoke_api_tokens": True},
            headers=await _sign_in(tab),
        )


async def _mint_a_token_with_a_lifetime_that_is_none(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        return await tab.post(
            "/api/tokens",
            json={"name": "cli", "expiresIn": "soon"},
            headers=await _sign_in(tab),
        )


async def _revoke_an_unknown_token(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        return await tab.delete("/api/tokens/nope", headers=await _sign_in(tab))


async def _invite_past_the_cap(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        signed_in = await _sign_in(tab)
        assert (await tab.post("/api/invites", json={}, headers=signed_in)).status_code == 200
        return await tab.post("/api/invites", json={}, headers=signed_in)


async def _revoke_an_invite_twice(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        signed_in = await _sign_in(tab)
        invite = (await tab.post("/api/invites", json={}, headers=signed_in)).json()
        path = f"/api/invites/{invite['code']}"
        assert (await tab.delete(path, headers=signed_in)).status_code == 200
        return await tab.delete(path, headers=signed_in)


async def _revoke_an_unknown_invite(deployment: Deployment) -> Response:
    async with _client(deployment) as tab:
        return await tab.delete("/api/invites/NOPE-NOPE-NOPE", headers=await _sign_in(tab))


_ONE_ATTEMPT = {"login_rate_limit_per_minute": 1}
_REFUSALS = {
    "login: wrong password": _Refusal(
        "post",
        "/api/auth/login",
        401,
        _login_with_a_wrong_password,
        code="invalid_credentials",
    ),
    "login: foreign origin": _Refusal(
        "post",
        "/api/auth/login",
        403,
        _login_from_another_origin,
        code="origin_not_allowed",
    ),
    "login: rate limit": _Refusal(
        "post",
        "/api/auth/login",
        429,
        _login_twice,
        code="login_rate_limited",
        deployment=_ONE_ATTEMPT,
    ),
    "register: unknown invite": _Refusal(
        "post",
        "/api/auth/register",
        400,
        _register_with_an_unknown_invite,
        code="invite_code_invalid",
    ),
    "register: username taken": _Refusal(
        "post",
        "/api/auth/register",
        400,
        _register_a_taken_username,
        code="username_taken",
    ),
    "register: unusable username": _Refusal(
        "post",
        "/api/auth/register",
        422,
        _register_an_unusable_username,
        code="username_invalid",
    ),
    "register: password too short": _Refusal(
        "post",
        "/api/auth/register",
        422,
        _register_a_short_password,
        code="password_policy_violation",
    ),
    "register: rate limit": _Refusal(
        "post",
        "/api/auth/register",
        429,
        _register_twice,
        code="registration_rate_limited",
        deployment={"registration_rate_limit_per_minute": 1},
    ),
    "register: invite guesses spent": _Refusal(
        "post",
        "/api/auth/register",
        429,
        _register_twice,
        code="invite_failures_exhausted",
        deployment={"invite_failure_limit": 1},
    ),
    "refresh: no session": _Refusal(
        "post", "/api/auth/refresh", 401, _refresh_without_a_session
    ),
    "refresh: rate limit": _Refusal(
        "post",
        "/api/auth/refresh",
        429,
        _refresh_twice,
        deployment={"refresh_rate_limit_per_minute": 1},
    ),
    "refresh without browser sessions: forged token": _Refusal(
        "post",
        "/api/auth/refresh",
        401,
        _refresh_with_a_forged_token,
        deployment={"browser_sessions": False},
    ),
    "refresh without browser sessions: rate limit": _Refusal(
        "post",
        "/api/auth/refresh",
        429,
        _refresh_with_a_forged_token_twice,
        deployment={"browser_sessions": False, "refresh_rate_limit_per_minute": 1},
    ),
    "logout: foreign origin": _Refusal(
        "post",
        "/api/auth/logout",
        403,
        _log_out_from_another_origin,
        code="origin_not_allowed",
    ),
    "revoke-all: foreign origin": _Refusal(
        "post",
        "/api/auth/revoke-all",
        403,
        _revoke_all_from_another_origin,
        code="origin_not_allowed",
    ),
    "password: wrong current password": _Refusal(
        "post",
        "/api/auth/password",
        400,
        _change_password_with_a_wrong_one,
        code="current_password_invalid",
    ),
    "password: new password too short": _Refusal(
        "post",
        "/api/auth/password",
        422,
        _change_password_to_a_short_one,
        code="password_policy_violation",
    ),
    "password: rate limit": _Refusal(
        "post",
        "/api/auth/password",
        429,
        _change_password_after_the_budget,
        code="password_change_rate_limited",
        deployment=_ONE_ATTEMPT,
    ),
    "password: API token": _Refusal(
        "post",
        "/api/auth/password",
        403,
        _change_password_with_an_api_token,
        code="password_change_requires_browser_session",
        deployment={"api_tokens_on_auth_routes": True},
    ),
    "sessions: list with an API token": _Refusal(
        "get",
        "/api/auth/sessions",
        403,
        _list_sessions_with_an_api_token,
        code="sessions_require_browser_session",
        deployment={"api_tokens_on_auth_routes": True},
    ),
    "sessions: sign out others with an API token": _Refusal(
        "post",
        "/api/auth/sessions/revoke-others",
        403,
        _sign_out_others_with_an_api_token,
        code="sessions_require_browser_session",
        deployment={"api_tokens_on_auth_routes": True},
    ),
    "sessions: sign out one with an API token": _Refusal(
        "delete",
        "/api/auth/sessions/{session_id}",
        403,
        _sign_out_a_session_with_an_api_token,
        code="sessions_require_browser_session",
        deployment={"api_tokens_on_auth_routes": True},
    ),
    "sessions: sign out one twice": _Refusal(
        "delete",
        "/api/auth/sessions/{session_id}",
        404,
        _sign_out_a_session_twice,
        code="session_not_found",
    ),
    "sessions: sign out one from a foreign origin": _Refusal(
        "delete",
        "/api/auth/sessions/{session_id}",
        403,
        _sign_out_a_session_from_another_origin,
        code="origin_not_allowed",
    ),
    "sessions: sign out others from a foreign origin": _Refusal(
        "post",
        "/api/auth/sessions/revoke-others",
        403,
        _sign_out_others_from_another_origin,
        code="origin_not_allowed",
    ),
    "password: foreign origin": _Refusal(
        "post",
        "/api/auth/password",
        403,
        _change_password_from_another_origin,
        code="origin_not_allowed",
    ),
    "password: token revocation the server cannot do": _Refusal(
        "post",
        "/api/auth/password",
        422,
        _change_password_and_revoke_tokens_the_server_has_none_of,
        code="api_token_revocation_unavailable",
        deployment={"api_tokens_on_auth_routes": True},
    ),
    "profile: another account's email": _Refusal(
        "patch", "/api/auth/me", 409, _take_another_accounts_email
    ),
    "profile: rate limit": _Refusal(
        "patch",
        "/api/auth/me",
        429,
        _update_the_profile_after_the_budget,
        deployment=_ONE_ATTEMPT,
    ),
    "tokens: lifetime that is none": _Refusal(
        "post",
        "/api/tokens",
        400,
        _mint_a_token_with_a_lifetime_that_is_none,
    ),
    "tokens: unknown token": _Refusal(
        "delete", "/api/tokens/{token_id}", 404, _revoke_an_unknown_token
    ),
    "invites: past the cap": _Refusal(
        "post",
        "/api/invites",
        409,
        _invite_past_the_cap,
        deployment={"invite_max_unused_per_user": 1},
    ),
    "invites: already revoked": _Refusal(
        "delete", "/api/invites/{code}", 400, _revoke_an_invite_twice
    ),
    "invites: unknown invite": _Refusal(
        "delete", "/api/invites/{code}", 404, _revoke_an_unknown_invite
    ),
}


def _published_details(response: dict[str, Any]) -> list[dict[str, Any]]:
    """Every ``detail`` schema the response publishes for a JSON body."""

    schema = response["content"]["application/json"]["schema"]
    bodies = schema["anyOf"] if set(schema) == {"anyOf"} else [schema]
    details: list[dict[str, Any]] = []
    for body in bodies:
        detail = body.get("properties", {}).get("detail")
        if detail is not None:
            details.extend(detail.get("anyOf", [detail]))
    return details


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(_REFUSALS))
async def test_a_refusal_of_a_kit_route_is_in_the_served_document(
    name: str,
    tmp_path: Path,
) -> None:
    refusal = _REFUSALS[name]
    deployment = await _deploy(tmp_path, **refusal.deployment)
    try:
        await add_user(deployment)
        answer = await refusal.provoke(deployment)
        async with _client(deployment) as client:
            document = (await client.get("/openapi.json")).json()
    finally:
        await deployment.engine.dispose()

    assert answer.status_code == refusal.status, answer.text
    detail = answer.json()["detail"]
    if refusal.code is not None:
        assert detail["code"] == refusal.code

    responses = document["paths"][refusal.path][refusal.method]["responses"]
    published = responses.get(str(answer.status_code))
    assert published is not None, (answer.status_code, sorted(responses))
    assert published["description"]
    details = _published_details(published)
    if isinstance(detail, str):
        assert {"type": "string"} in details, details
    else:
        codes = {
            code
            for schema in details
            for code in schema.get("properties", {}).get("code", {}).get("enum", [])
        }
        assert detail["code"] in codes, (detail["code"], sorted(codes))
    if answer.status_code == 429:
        assert int(answer.headers["retry-after"]) >= 1
        assert "Retry-After" in published.get("headers", {})
    if "set-cookie" in answer.headers:
        assert "Set-Cookie" in published.get("headers", {})


@pytest.mark.asyncio
async def test_a_route_lists_no_refusal_its_configuration_rules_out(
    tmp_path: Path,
) -> None:
    # Without a limit there is no 429 to retry, and without browser sessions
    # no route looks at the Origin header.
    deployment = await _deploy(
        tmp_path,
        browser_sessions=False,
        login_rate_limit_per_minute=None,
        refresh_rate_limit_per_minute=None,
        registration_rate_limit_per_minute=None,
        invite_failure_limit=None,
    )
    try:
        async with _client(deployment) as client:
            paths = (await client.get("/openapi.json")).json()["paths"]
    finally:
        await deployment.engine.dispose()

    assert set(paths["/api/auth/login"]["post"]["responses"]) == {
        "200",
        "401",
        "408",
        "413",
        "422",
        "503",
    }
    assert "429" not in paths["/api/auth/register"]["post"]["responses"]
    assert "429" not in paths["/api/auth/refresh"]["post"]["responses"]
    assert "429" not in paths["/api/auth/me"]["patch"]["responses"]
    assert "429" not in paths["/api/tokens"]["post"]["responses"]

    # The routes only browser sessions mount, with the limits off, a token
    # model and no cap on unused invites.
    deployment = await _deploy(
        tmp_path / "browser",
        login_rate_limit_per_minute=None,
        invite_max_unused_per_user=None,
    )
    try:
        async with _client(deployment) as client:
            paths = (await client.get("/openapi.json")).json()["paths"]
    finally:
        await deployment.engine.dispose()

    password = paths["/api/auth/password"]["post"]["responses"]
    assert "429" not in password
    assert "password_policy_violation" in str(password["422"])
    assert "api_token_revocation_unavailable" not in str(password["422"])
    assert "409" not in paths["/api/invites"]["post"]["responses"]


@pytest.mark.asyncio
async def test_minting_a_token_publishes_no_password_refusal(tmp_path: Path) -> None:
    # The login limit is on, but POST /tokens no longer checks a password,
    # so it has no 429 and no current_password_invalid to retry or show.
    deployment = await _deploy(tmp_path, token_requires_password=True)
    try:
        async with _client(deployment) as client:
            paths = (await client.get("/openapi.json")).json()["paths"]
    finally:
        await deployment.engine.dispose()

    responses = paths["/api/tokens"]["post"]["responses"]
    assert "429" not in responses
    assert "current_password_invalid" not in str(responses)
    assert "429" in paths["/api/auth/login"]["post"]["responses"]


@pytest.mark.asyncio
async def test_answers_the_kit_computes_itself_publish_closed_schemas(
    tmp_path: Path,
) -> None:
    # The kit writes every field of these answers, so the contract can say
    # there are no others. The /auth/me projection stays open: applications
    # add their own fields to it.
    deployment = await _deploy(tmp_path)
    try:
        await add_user(deployment)
        async with _client(deployment) as tab:
            signed_in = await _sign_in(tab)
            document = (await tab.get("/openapi.json")).json()
            answers = {
                ("get", "/api/health"): await tab.get("/api/health"),
                ("get", "/api/version"): await tab.get("/api/version"),
                ("post", "/api/invites"): (
                    invite := await tab.post("/api/invites", json={}, headers=signed_in)
                ),
                ("delete", "/api/invites/{code}"): await tab.delete(
                    f"/api/invites/{invite.json()['code']}", headers=signed_in
                ),
                ("get", "/api/auth/me"): await tab.get("/api/auth/me", headers=signed_in),
                ("post", "/api/auth/refresh"): await tab.post("/api/auth/refresh"),
                ("post", "/api/auth/logout"): await tab.post("/api/auth/logout"),
            }
    finally:
        await deployment.engine.dispose()

    def published(method: str, path: str) -> dict[str, Any]:
        schema = document["paths"][path][method]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        return document["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]

    for (method, path), answer in answers.items():
        assert answer.status_code == 200, (path, answer.text)
        schema = published(method, path)
        assert set(answer.json()) <= set(schema["properties"]), path
        if path == "/api/auth/me":
            assert schema.get("additionalProperties") is not False
        else:
            assert schema.get("additionalProperties") is False, path
