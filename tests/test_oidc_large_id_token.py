"""An ID token made large by its claims, as Authentik makes one with an
uploaded avatar: the picture as a ``data:`` URI, base64 in the URI and base64
again in the token, and the same claims once more in its access token.

Through the sign-in routes, as in ``test_oidc_picture``.
"""

from __future__ import annotations

import logging

import pytest

from inator_backend_kit.oidc.provider import MAX_ID_TOKEN_BYTES, MAX_TOKEN_RESPONSE_BYTES

from _oidc_deploy import landing, refreshed_user, sso_round_trip
from _picture_server import RED, noisy_png
from test_oidc_picture import _closing, _colour, _deploy, _sign_in
from test_oidc_picture_authentik import NO_NETWORK, data_uri

pytestmark = pytest.mark.asyncio

SERVICE_LOGGER = "inator_backend_kit.oidc.service"


async def test_a_picture_of_a_few_hundred_kb_in_the_id_token_signs_in_and_is_the_avatar(tmp_path):
    sso, _ = await _deploy(tmp_path, **NO_NETWORK)
    sso.idp.access_token_with_claims = True
    uri = data_uri("image/png", noisy_png(RED, edge=340))
    # ~230 KB of PNG: a ~310 KB URI, a ~410 KB token, twice in the response.
    assert len(uri) > 300_000
    me, headers, browser = await _sign_in(sso, uri)
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "red"


async def _refused(sso, picture: str, caplog) -> list[str]:
    sso.idp.id_token_claims["picture"] = picture
    async with sso.client() as browser:
        with caplog.at_level(logging.WARNING, logger=SERVICE_LOGGER):
            done = await sso_round_trip(browser, sso.idp, subject="big-sub")
        assert landing(done) == ("/login", {"sso_error": "token_invalid"})
        assert await refreshed_user(browser) is None
    return [r.getMessage() for r in caplog.records if r.name == SERVICE_LOGGER]


async def test_an_id_token_past_the_cap_is_refused_as_an_invalid_token(tmp_path, caplog):
    sso, _ = await _deploy(tmp_path, **NO_NETWORK)
    logged = await _refused(sso, "data:image/png;base64," + "A" * MAX_ID_TOKEN_BYTES, caplog)
    assert any(f"larger than {MAX_ID_TOKEN_BYTES} bytes" in m for m in logged), logged


async def test_a_token_response_past_the_cap_is_refused_unread(tmp_path, caplog):
    sso, _ = await _deploy(tmp_path, **NO_NETWORK)
    sso.idp.access_token_with_claims = True
    logged = await _refused(
        sso, "data:image/png;base64," + "A" * (MAX_TOKEN_RESPONSE_BYTES // 2), caplog
    )
    assert any(
        f"token response is larger than {MAX_TOKEN_RESPONSE_BYTES} bytes" in m for m in logged
    ), logged
