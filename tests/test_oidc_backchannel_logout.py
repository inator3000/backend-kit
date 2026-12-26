"""The provider ends sessions: OpenID Connect Back-Channel Logout 1.0.

Authentik POSTs a signed ``logout_token`` to
``/api/auth/oidc/<slug>/backchannel-logout`` when a user signs out there,
an admin ends their session, or the user is deactivated. A token that
passes every check ends the sessions it names; anything else is a 400 and
ends nothing.
"""

from __future__ import annotations

import time

import pytest
from fastapi import Depends, FastAPI
from sqlalchemy.exc import OperationalError

from inator_backend_kit.dependency_error_responses import (
    DATABASE_BUSY_RESPONSE,
    declare_dependency_error_responses,
    install_dependency_error_responses,
)
from inator_backend_kit.oidc.sql import SQLOidcAccounts
from inator_backend_kit.oidc.testing import FakeOidcProvider, other_rsa_key

from _oidc_deploy import (
    PASSWORD,
    BrowserSession,
    SsoBrowserSession,
    bearer,
    deploy,
    first_admin,
    invited,
    link,
    refreshed_user,
    sso_round_trip,
)

pytestmark = pytest.mark.asyncio

ENDPOINT = "/api/auth/oidc/sso/backchannel-logout"
EVENT = "http://schemas.openid.net/event/backchannel-logout"


async def _ready(tmp_path, **options):
    """An admin who linked ``jordan-sub``."""

    options.setdefault("session_model", SsoBrowserSession)
    sso = await deploy(tmp_path, **options)
    async with sso.client() as http:
        admin = await first_admin(http)
        assert (await link(http, admin, sso.idp, subject="jordan-sub")).status_code == 303
    return sso, admin


async def _post(sso, token, *, content_type="application/x-www-form-urlencoded"):
    # Server to server: no cookie, no Origin.
    async with sso.client() as server:
        del server.headers["Origin"]
        body = f"logout_token={token}" if token is not None else ""
        return await server.post(ENDPOINT, content=body, headers={"Content-Type": content_type})


async def test_a_logout_naming_the_providers_session_ends_the_sessions_it_started(tmp_path):
    sso, _ = await _ready(tmp_path)
    async with sso.client() as laptop, sso.client("203.0.113.20") as phone:
        await sso_round_trip(laptop, sso.idp, subject="jordan-sub", sid="authentik-session-1")
        await sso_round_trip(phone, sso.idp, subject="jordan-sub", sid="authentik-session-2")
        refreshed = await laptop.post("/api/auth/refresh")
        access = bearer(refreshed)
        answer = await _post(sso, sso.idp.logout_token(subject="jordan-sub", sid="authentik-session-1"))
        assert answer.status_code == 200, answer.text
        assert answer.headers["cache-control"] == "no-store"
        assert answer.json() == {"ok": True}
        assert await refreshed_user(laptop) is None
        # The access token the ended session handed out is refused at once.
        assert (await laptop.get("/api/auth/me", headers=access)).status_code == 401
        # The provider's other session is another browser: it stays.
        assert (await refreshed_user(phone))["username"] == "jordan"


async def test_a_logout_naming_only_the_subject_ends_every_session_single_sign_on_started(tmp_path):
    sso, _ = await _ready(tmp_path)
    async with sso.client() as laptop, sso.client("203.0.113.20") as phone, sso.client() as password:
        await sso_round_trip(laptop, sso.idp, subject="jordan-sub", sid="s1")
        await sso_round_trip(phone, sso.idp, subject="jordan-sub")
        await first_admin_login(password)
        assert (await _post(sso, sso.idp.logout_token(subject="jordan-sub"))).status_code == 200
        assert await refreshed_user(laptop) is None
        assert await refreshed_user(phone) is None
        # A password session is not the provider's to end.
        assert (await refreshed_user(password))["username"] == "jordan"


async def first_admin_login(http):
    response = await http.post("/api/auth/login", json={"username": "jordan", "password": PASSWORD})
    assert response.status_code == 200, response.text


async def test_a_logout_naming_only_the_providers_session_ends_it(tmp_path):
    sso, _ = await _ready(tmp_path)
    async with sso.client() as laptop:
        await sso_round_trip(laptop, sso.idp, subject="jordan-sub", sid="s1")
        assert (await _post(sso, sso.idp.logout_token(sid="s1"))).status_code == 200
        assert await refreshed_user(laptop) is None


async def test_without_the_session_column_the_subjects_sessions_end(tmp_path):
    sso, _ = await _ready(tmp_path, session_model=BrowserSession)
    async with sso.client() as laptop:
        await sso_round_trip(laptop, sso.idp, subject="jordan-sub", sid="s1")
        assert (await _post(sso, sso.idp.logout_token(subject="jordan-sub", sid="s1"))).status_code == 200
        assert await refreshed_user(laptop) is None


async def test_a_logout_for_someone_unknown_ends_nothing_and_is_accepted(tmp_path):
    sso, _ = await _ready(tmp_path)
    async with sso.client() as laptop:
        await sso_round_trip(laptop, sso.idp, subject="jordan-sub", sid="s1")
        assert (await _post(sso, sso.idp.logout_token(subject="stranger", sid="s1"))).status_code == 200
        assert (await refreshed_user(laptop))["username"] == "jordan"


def _refused_tokens(idp: FakeOidcProvider):
    now = int(time.time())
    return {
        "another issuer": idp.logout_token(subject="jordan-sub", iss="https://evil.test/"),
        "another audience": idp.logout_token(subject="jordan-sub", aud="other-client"),
        "issued in the future": idp.logout_token(subject="jordan-sub", iat=now + 3600),
        "issued long ago": idp.logout_token(subject="jordan-sub", iat=now - 3600, exp=now + 300),
        "expired": idp.logout_token(subject="jordan-sub", exp=now - 3600),
        "no events": idp.logout_token(subject="jordan-sub", events=None),
        "another event": idp.logout_token(subject="jordan-sub", events={"urn:other": {}}),
        "an event that is no object": idp.logout_token(subject="jordan-sub", events={EVENT: "x"}),
        "a nonce (an ID token)": idp.logout_token(subject="jordan-sub", nonce="n"),
        "no jti": idp.logout_token(subject="jordan-sub", jti=None),
        "neither sub nor sid": idp.logout_token(),
        "signed by another key": _signed_by_another_key(idp),
        "HS256": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJtaXNha2Etc3ViIn0.c2ln",
        "not a JWT": "not-a-token",
    }


def _signed_by_another_key(idp: FakeOidcProvider) -> str:
    own = idp.sign_with
    idp.sign_with = other_rsa_key()
    try:
        return idp.logout_token(subject="jordan-sub", header={"kid": idp.key.kid})
    finally:
        idp.sign_with = own


async def test_a_token_failing_any_check_is_refused_and_ends_nothing(tmp_path):
    sso, _ = await _ready(tmp_path)
    async with sso.client() as laptop:
        await sso_round_trip(laptop, sso.idp, subject="jordan-sub", sid="s1")
        for case, token in _refused_tokens(sso.idp).items():
            answer = await _post(sso, token)
            assert answer.status_code == 400, case
            assert answer.json()["error"] == "invalid_request", case
        assert (await refreshed_user(laptop))["username"] == "jordan"


async def test_a_token_is_acted_on_once(tmp_path):
    sso, _ = await _ready(tmp_path)
    token = sso.idp.logout_token(subject="jordan-sub", sid="s1")
    assert (await _post(sso, token)).status_code == 200
    async with sso.client() as laptop:
        await sso_round_trip(laptop, sso.idp, subject="jordan-sub", sid="s1")
        replayed = await _post(sso, token)
        assert replayed.status_code == 400
        assert (await refreshed_user(laptop))["username"] == "jordan"


async def test_a_request_that_is_not_one_logout_token_form_is_refused(tmp_path):
    sso, _ = await _ready(tmp_path)
    token = sso.idp.logout_token(subject="jordan-sub")
    assert (await _post(sso, token, content_type="application/json")).status_code == 400
    assert (await _post(sso, None)).status_code == 400


async def test_a_provider_whose_keys_cannot_be_had_is_told_to_retry(tmp_path):
    idp = FakeOidcProvider(failures={"discovery": 503})
    sso = await deploy(tmp_path, idp=idp, session_model=SsoBrowserSession)
    answer = await _post(sso, idp.logout_token(subject="jordan-sub"))
    assert answer.status_code == 503
    assert answer.json()["error"] == "temporarily_unavailable"


async def test_single_sign_on_switched_off_refuses_it(tmp_path):
    sso = await deploy(tmp_path, enabled=False, session_model=SsoBrowserSession)
    assert (await _post(sso, sso.idp.logout_token(subject="jordan-sub"))).status_code == 400


async def test_a_session_that_recorded_no_provider_session_is_ended_by_its_subject(tmp_path):
    sso, admin = await _ready(tmp_path)
    kuroko = await invited(sso, admin, "kuroko")
    async with sso.client() as http:
        assert (await link(http, kuroko, sso.idp, subject="kuroko-sub")).status_code == 303
    async with (
        sso.client() as old,
        sso.client("203.0.113.20") as other,
        sso.client("203.0.113.21") as password,
        sso.client("203.0.113.22") as someone_else,
    ):
        # Signed in before the column existed, or with an ID token without sid.
        await sso_round_trip(old, sso.idp, subject="jordan-sub")
        await sso_round_trip(other, sso.idp, subject="jordan-sub", sid="authentik-session-2")
        await first_admin_login(password)
        # Another account's single sign-on session without a recorded sid.
        await sso_round_trip(someone_else, sso.idp, subject="kuroko-sub")
        token = sso.idp.logout_token(subject="jordan-sub", sid="authentik-session-1")
        assert (await _post(sso, token)).status_code == 200
        assert await refreshed_user(old) is None
        assert (await refreshed_user(other))["username"] == "jordan"
        # Neither the account's password session nor another account's.
        assert (await refreshed_user(password))["username"] == "jordan"
        assert (await refreshed_user(someone_else))["username"] == "kuroko"


async def test_a_token_whose_sessions_could_not_be_ended_is_acted_on_when_sent_again(
    tmp_path, monkeypatch
):
    sso, _ = await _ready(tmp_path)
    end = SQLOidcAccounts.end_browser_sessions
    calls = []

    async def fails_once(self, *args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise OperationalError("UPDATE", {}, Exception("database is locked"))
        return await end(self, *args, **kwargs)

    monkeypatch.setattr(SQLOidcAccounts, "end_browser_sessions", fails_once)
    async with sso.client() as laptop:
        await sso_round_trip(laptop, sso.idp, subject="jordan-sub", sid="s1")
        token = sso.idp.logout_token(subject="jordan-sub", sid="s1")
        with pytest.raises(OperationalError):
            await _post(sso, token)
        assert (await refreshed_user(laptop))["username"] == "jordan"
        # The provider retries the same token.
        assert (await _post(sso, token)).status_code == 200
        assert await refreshed_user(laptop) is None


async def test_the_answers_are_documented_with_their_body_beside_a_busy_database(tmp_path):
    """An application lists the coded 503 ``database_busy`` on every route that
    uses its session; the provider's own 503 body must not hide it."""

    async def get_db():
        yield None

    declare_dependency_error_responses(get_db, DATABASE_BUSY_RESPONSE)
    sso, _admin = await _ready(tmp_path)
    try:
        application = FastAPI()
        install_dependency_error_responses(application)
        application.include_router(sso.app.router, dependencies=[Depends(get_db)])
        document = application.openapi()
        answers = document["paths"][ENDPOINT.replace("/sso/", "/{slug}/")]["post"]["responses"]
        refused = await _post(sso, "not-a-token")
    finally:
        await sso.engine.dispose()

    # Typed like every other success: an application's smoke check can require it.
    success = answers["200"]["content"]["application/json"]["schema"]
    assert success["$ref"].rsplit("/", 1)[1] == "OperationOkOut"
    schema = answers["400"]["content"]["application/json"]["schema"]
    fields = document["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]["properties"]
    assert refused.status_code == 400 and set(refused.json()) == set(fields)
    busy = answers["503"]["content"]["application/json"]["schema"]["anyOf"]
    assert schema in busy
    assert "database_busy" in str(busy)
