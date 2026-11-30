"""The provider's picture (the ID token's ``picture``) as the account avatar.

Each test signs in through the routes against ``FakeOidcProvider``; the
picture is served by a real local HTTP server, so what the backend fetched
(and what it refused to fetch) is counted where it would have arrived.
"""

from __future__ import annotations

import ipaddress
import logging
import time
from contextlib import asynccontextmanager
from io import BytesIO
from dataclasses import replace
from typing import Any

import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import select, update

from inator_backend_kit.oidc import oidc_config_from_env
from inator_backend_kit.outbound_targets import OutboundTargetPolicy

from inator_backend_kit.oidc import UUIDv7OidcIdentityMixin

from _oidc_deploy import (
    Base,
    OidcIdentity,
    UserAvatar,
    bearer,
    deploy,
    first_admin,
    landing,
    link,
    sso_round_trip,
)
from _picture_server import BLUE, RED, png, picture_server, slow, stream


class PlainIdentity(UUIDv7OidcIdentityMixin, Base):
    __tablename__ = "plain_oidc_identities"

pytestmark = pytest.mark.asyncio

GREEN = (30, 200, 30)
# The test server listens on loopback, which the default policy refuses.
LOOPBACK = OutboundTargetPolicy(allowed_networks=(ipaddress.ip_network("127.0.0.1/32"),))
SECRET = "sig=secret-token-7f3a"


@asynccontextmanager
async def _closing(browser: AsyncClient):
    try:
        yield browser
    finally:
        await browser.aclose()


@pytest.fixture
def server():
    with picture_server() as running:
        yield running


async def _deploy(tmp_path, **options: Any):
    options.setdefault("picture_policy", LOOPBACK)
    options.setdefault("picture_allow_http", True)
    sso = await deploy(tmp_path, registration=True, avatars=True, **options)
    async with sso.client() as http:
        admin = await first_admin(http)
    return sso, admin


async def _me(browser: AsyncClient) -> tuple[dict[str, Any], dict[str, str]]:
    refreshed = await browser.post("/api/auth/refresh")
    assert refreshed.status_code == 200, refreshed.text
    headers = bearer(refreshed)
    me = await browser.get("/api/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    return me.json(), headers


async def _sign_in(sso, picture: str | None, *, subject: str = "rei-sub"):
    """Sign in by SSO with ``picture`` in the ID token: (me, headers, browser)."""

    sso.idp.id_token_claims["picture"] = picture
    browser = sso.client()
    done = await sso_round_trip(browser, sso.idp, subject=subject, preferred_username="rei")
    assert landing(done) == ("/", {}), done.headers.get("location")
    me, headers = await _me(browser)
    return me, headers, browser


def _nearest(colour: tuple[int, ...]) -> str:
    names = {"red": RED, "blue": BLUE, "green": GREEN}
    return min(names, key=lambda n: sum((a - b) ** 2 for a, b in zip(names[n], colour[:3])))


async def _colour(browser: AsyncClient, headers: dict[str, str], me: dict[str, Any]) -> str | None:
    """The served avatar's colour, or None without one."""

    if me["avatar"] is None:
        return None
    served = await browser.get(me["avatar"], headers=headers)
    assert served.status_code == 200, served.text
    image = Image.open(BytesIO(served.content)).convert("RGB")
    return _nearest(image.getpixel((image.width // 2, image.height // 2)))


async def _upload(browser: AsyncClient, headers: dict[str, str], colour) -> None:
    answer = await browser.put(
        "/api/auth/avatar",
        headers=headers,
        files={"file": ("me.png", png(colour), "image/png")},
        data={"crop_x": "0", "crop_y": "0", "crop_w": "1", "crop_h": "1"},
    )
    assert answer.status_code == 200, answer.text


async def test_a_sign_in_with_a_picture_sets_the_avatar(tmp_path, server):
    sso, _ = await _deploy(tmp_path)
    url = server.image("/rei.png", RED)
    me, headers, browser = await _sign_in(sso, url)
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "red"
    # Fetched like any stranger would: no cookie, no credentials of ours.
    assert server.hits["/rei.png"] == 1
    sent = server.headers_seen[-1]
    assert "cookie" not in sent and "authorization" not in sent


async def test_linking_an_identity_brings_its_picture(tmp_path, server):
    sso, admin = await _deploy(tmp_path)
    sso.idp.id_token_claims["picture"] = server.image("/misaka.png", BLUE)
    async with sso.client() as http:
        assert (await link(http, admin, sso.idp, subject="misaka-sub")).status_code == 303
        me = (await http.get("/api/auth/me", headers=admin)).json()
        assert await _colour(http, admin, me) == "blue"


async def test_the_same_picture_url_is_not_fetched_again(tmp_path, server):
    sso, _ = await _deploy(tmp_path)
    url = server.image("/rei.png", RED)
    for _ in range(3):
        me, headers, browser = await _sign_in(sso, url)
        async with _closing(browser):
            assert await _colour(browser, headers, me) == "red"
    assert server.hits["/rei.png"] == 1


async def test_a_new_picture_url_replaces_the_provider_picture(tmp_path, server):
    sso, _ = await _deploy(tmp_path)
    await (await _sign_in(sso, server.image("/old.png", RED)))[2].aclose()
    me, headers, browser = await _sign_in(sso, server.image("/new.png", BLUE))
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "blue"


async def test_a_manual_upload_is_never_overwritten(tmp_path, server):
    sso, _ = await _deploy(tmp_path)
    me, headers, browser = await _sign_in(sso, server.image("/old.png", RED))
    async with _closing(browser):
        await _upload(browser, headers, GREEN)
    for picture in (server.url("/old.png"), server.image("/new.png", BLUE)):
        me, headers, browser = await _sign_in(sso, picture)
        async with _closing(browser):
            assert await _colour(browser, headers, me) == "green"
    assert server.hits["/new.png"] == 0


async def test_an_upload_during_the_fetch_wins(tmp_path, server, monkeypatch):
    from sqlalchemy import select

    from inator_backend_kit.oidc.pictures import PictureFetcher

    sso, _ = await _deploy(tmp_path)
    old = server.image("/old.png", RED)
    me, headers, browser = await _sign_in(sso, old)
    await browser.aclose()
    real = PictureFetcher.fetch

    async def upload_meanwhile(self, url):
        # The user uploads in another tab while the provider's picture downloads.
        async with sso.client() as tab:
            await _upload(tab, headers, GREEN)
        return await real(self, url)

    monkeypatch.setattr(PictureFetcher, "fetch", upload_meanwhile)
    me, headers, browser = await _sign_in(sso, server.image("/new.png", BLUE))
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "green"
    assert server.hits["/new.png"] == 1
    async with sso.sessions() as db:
        kept = (await db.execute(select(OidcIdentity.picture_url))).scalar_one()
    # Still the picture it last made: the upload is not taken for the provider's.
    assert kept == old


async def test_a_picture_uploaded_before_linking_is_kept(tmp_path, server):
    sso, admin = await _deploy(tmp_path)
    sso.idp.id_token_claims["picture"] = server.image("/misaka.png", BLUE)
    async with sso.client() as http:
        await _upload(http, admin, GREEN)
        assert (await link(http, admin, sso.idp, subject="misaka-sub")).status_code == 303
        me = (await http.get("/api/auth/me", headers=admin)).json()
        assert await _colour(http, admin, me) == "green"


async def test_deleting_the_uploaded_picture_brings_the_provider_one_back(tmp_path, server):
    sso, _ = await _deploy(tmp_path)
    url = server.image("/rei.png", RED)
    me, headers, browser = await _sign_in(sso, url)
    async with _closing(browser):
        await _upload(browser, headers, GREEN)
        assert (await browser.delete("/api/auth/avatar", headers=headers)).status_code == 204
    me, headers, browser = await _sign_in(sso, url)
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "red"


async def test_a_sign_in_without_a_picture_keeps_the_avatar(tmp_path, server):
    sso, _ = await _deploy(tmp_path)
    await (await _sign_in(sso, server.image("/rei.png", RED)))[2].aclose()
    me, headers, browser = await _sign_in(sso, None)
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "red"


async def test_switched_off_nothing_is_fetched(tmp_path, server):
    sso, _ = await _deploy(tmp_path, sync_picture=False)
    me, _, browser = await _sign_in(sso, server.image("/rei.png", RED))
    await browser.aclose()
    assert me["avatar"] is None
    assert server.hits["/rei.png"] == 0


async def test_the_settings_are_read_at_each_sign_in(tmp_path, server):
    # The application's own OidcConfig is the one read, as for the provider:
    # what it changes after start (a test, an admin reload) takes effect.
    sso, _ = await _deploy(tmp_path)
    sso.oidc.sync_picture = False
    me, _, browser = await _sign_in(sso, server.image("/rei.png", RED))
    await browser.aclose()
    assert me["avatar"] is None
    sso.oidc.sync_picture = True
    me, headers, browser = await _sign_in(sso, server.url("/rei.png"))
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "red"


async def test_up_to_three_redirects_are_followed(tmp_path, server):
    sso, _ = await _deploy(tmp_path)
    server.image("/rei.png", RED)
    server.redirect("/r3", "/rei.png")
    server.redirect("/r2", server.url("/r3"))
    first = server.redirect("/r1", "/r2")
    me, headers, browser = await _sign_in(sso, first)
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "red"


def _refusals(server) -> dict[str, tuple[dict[str, Any], str, str]]:
    """name -> (deploy options, picture URL, what the warning says)."""

    big = png(RED) + b"\0" * (6 * 1024 * 1024)
    server.routes["/big.png"] = (200, {"Content-Type": "image/png"}, big)
    server.routes["/endless.png"] = (200, {"Content-Type": "image/png"}, stream(8 * 1024 * 1024))
    server.routes["/page"] = (200, {"Content-Type": "text/html"}, png(RED))
    server.routes["/junk.png"] = (200, {"Content-Type": "image/png"}, b"GIF89a not really" * 50)
    server.image("/rei.png", RED)
    for hop in range(1, 5):
        server.redirect(f"/hop{hop}", f"/hop{hop + 1}" if hop < 4 else "/rei.png")
    return {
        "loopback": ({"picture_policy": OutboundTargetPolicy()}, server.url("/rei.png"), "loopback"),
        "plain http": ({"picture_allow_http": False}, server.url("/rei.png"), "https"),
        "redirect to a private address": (
            {}, server.redirect("/to-lan", "http://10.20.30.40/x.png"), "private",
        ),
        "redirect to the metadata address": (
            {}, server.redirect("/to-meta", "http://169.254.169.254/latest/meta-data"), "metadata",
        ),
        "four redirects": ({}, server.url("/hop1"), "redirects"),
        "too large": ({}, server.url("/big.png"), "larger"),
        "too large without a length": ({}, server.url("/endless.png"), "larger"),
        "not an image": ({}, server.url("/page"), "not an image"),
        "bytes that are no picture": ({}, server.url("/junk.png"), "not a picture"),
        "an error answer": ({}, server.url("/missing.png"), "404"),
    }


@pytest.mark.parametrize(
    "case",
    [
        "loopback",
        "plain http",
        "redirect to a private address",
        "redirect to the metadata address",
        "four redirects",
        "too large",
        "too large without a length",
        "not an image",
        "bytes that are no picture",
        "an error answer",
    ],
)
async def test_a_refused_picture_still_signs_in_without_it(tmp_path, server, caplog, case):
    options, url, says = _refusals(server)[case]
    sso, _ = await _deploy(tmp_path, **options)
    with caplog.at_level(logging.WARNING):
        me, _, browser = await _sign_in(sso, f"{url}?{SECRET}")
    await browser.aclose()
    assert me["avatar"] is None
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(says in w for w in warnings), warnings
    # The URL's query (a provider may sign it) is never logged.
    assert not any("secret-token" in w for w in warnings), warnings
    if case in ("loopback", "plain http"):
        assert sum(server.hits.values()) == 0


async def test_a_failing_picture_keeps_the_previous_one(tmp_path, server, caplog):
    sso, _ = await _deploy(tmp_path)
    await (await _sign_in(sso, server.image("/rei.png", RED)))[2].aclose()
    server.routes["/broken.png"] = (500, {}, b"")
    with caplog.at_level(logging.WARNING):
        me, headers, browser = await _sign_in(sso, server.url("/broken.png"))
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "red"
    assert server.hits["/broken.png"] == 1
    # Not stored as the provider's current picture: the next sign-in tries again.
    await (await _sign_in(sso, server.url("/broken.png")))[2].aclose()
    assert server.hits["/broken.png"] == 2


async def test_a_slow_picture_host_gives_up_and_signs_in(tmp_path, server):
    sso, _ = await _deploy(tmp_path, picture_timeout_seconds=0.5)
    server.routes["/slow.png"] = (200, {"Content-Type": "image/png"}, slow(3))
    started = time.monotonic()
    me, _, browser = await _sign_in(sso, server.url("/slow.png"))
    await browser.aclose()
    assert me["avatar"] is None
    assert time.monotonic() - started < 2.5


async def test_without_the_picture_columns_sign_in_works_as_before(tmp_path, server):
    # An identity table without OidcIdentityPictureMixin: nothing is fetched.
    sso, _ = await _deploy(tmp_path, identity_model=PlainIdentity)
    me, _, browser = await _sign_in(sso, server.image("/rei.png", RED))
    await browser.aclose()
    assert me["avatar"] is None
    assert server.hits["/rei.png"] == 0


async def test_the_environment_switches_it_off(monkeypatch):
    Identity = OidcIdentity
    monkeypatch.delenv("OIDC_SYNC_PICTURE", raising=False)
    assert oidc_config_from_env(Identity).sync_picture is True
    monkeypatch.setenv("OIDC_SYNC_PICTURE", "false")
    assert oidc_config_from_env(Identity).sync_picture is False
    monkeypatch.setenv("OIDC_SYNC_PICTURE", "maybe")
    with pytest.raises(ValueError, match="OIDC_SYNC_PICTURE"):
        oidc_config_from_env(Identity)
    monkeypatch.delenv("OIDC_SYNC_PICTURE")
    monkeypatch.setenv("OIDC_PICTURE_ALLOW_HTTP", "on")
    assert oidc_config_from_env(Identity).picture_allow_http is True
    monkeypatch.setenv("OIDC_PICTURE_ALLOWED_NETWORKS", "192.168.1.0/24")
    policy = oidc_config_from_env(Identity).picture_policy
    assert policy.address_problem(ipaddress.ip_address("192.168.1.7")) is None
    assert policy.address_problem(ipaddress.ip_address("10.0.0.7")) is not None


# -- where the avatar came from (``avatar_source`` in /auth/me) ----------------


def _source(me: dict[str, Any]) -> tuple[str | None, str | None]:
    return me["avatar_source"], me["avatar_sso_label"]


async def test_a_synced_picture_says_it_comes_from_the_provider(tmp_path, server):
    sso, _ = await _deploy(tmp_path)
    me, _, browser = await _sign_in(sso, server.image("/rei.png", RED))
    await browser.aclose()
    assert me["avatar"] is not None
    assert _source(me) == ("sso", "Authentik")


async def test_the_provider_is_named_by_its_button_label(tmp_path, server):
    sso, _ = await _deploy(tmp_path, label="Company login")
    me, _, browser = await _sign_in(sso, server.image("/rei.png", RED))
    await browser.aclose()
    assert _source(me) == ("sso", "Company login")


async def test_an_uploaded_picture_says_it_was_uploaded(tmp_path, server):
    sso, _ = await _deploy(tmp_path)
    url = server.image("/rei.png", RED)
    me, headers, browser = await _sign_in(sso, url)
    async with _closing(browser):
        await _upload(browser, headers, GREEN)
        me = (await browser.get("/api/auth/me", headers=headers)).json()
        assert _source(me) == ("upload", None)
    # The next sign-in keeps the upload, and says so.
    me, _, browser = await _sign_in(sso, url)
    await browser.aclose()
    assert _source(me) == ("upload", None)


async def test_removing_the_upload_says_nothing_until_the_provider_one_is_back(tmp_path, server):
    sso, _ = await _deploy(tmp_path)
    url = server.image("/rei.png", RED)
    me, headers, browser = await _sign_in(sso, url)
    async with _closing(browser):
        await _upload(browser, headers, GREEN)
        assert (await browser.delete("/api/auth/avatar", headers=headers)).status_code == 204
        me = (await browser.get("/api/auth/me", headers=headers)).json()
        assert me["avatar"] is None
        assert _source(me) == (None, None)
    me, _, browser = await _sign_in(sso, url)
    await browser.aclose()
    assert _source(me) == ("sso", "Authentik")


async def test_an_account_without_a_picture_has_no_source(tmp_path, server):
    sso, admin = await _deploy(tmp_path)
    async with sso.client() as http:
        me = (await http.get("/api/auth/me", headers=admin)).json()
    assert _source(me) == (None, None)


async def test_a_picture_uploaded_before_linking_stays_an_upload(tmp_path, server):
    sso, admin = await _deploy(tmp_path)
    sso.idp.id_token_claims["picture"] = server.image("/misaka.png", BLUE)
    async with sso.client() as http:
        await _upload(http, admin, GREEN)
        assert (await link(http, admin, sso.idp, subject="misaka-sub")).status_code == 303
        me = (await http.get("/api/auth/me", headers=admin)).json()
    assert _source(me) == ("upload", None)


async def test_without_the_picture_columns_every_picture_is_an_upload(tmp_path, server):
    sso, admin = await _deploy(tmp_path, identity_model=PlainIdentity)
    async with sso.client() as http:
        await _upload(http, admin, GREEN)
        me = (await http.get("/api/auth/me", headers=admin)).json()
    assert _source(me) == ("upload", None)


async def test_the_source_is_in_the_me_schema(tmp_path):
    # Applications generate their client types from the OpenAPI document.
    sso, _ = await _deploy(tmp_path)
    schema = sso.app.openapi()
    me = schema["paths"]["/api/auth/me"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    name = me["$ref"].rsplit("/", 1)[-1]
    properties = schema["components"]["schemas"][name]["properties"]
    source = properties["avatar_source"]
    assert sorted(v for option in source["anyOf"] for v in option.get("enum", [])) == ["sso", "upload"]
    assert {"type": "null"} in source["anyOf"]
    assert {"type": "null"} in properties["avatar_sso_label"]["anyOf"]


async def test_with_the_sync_off_the_provider_picture_is_the_account_s_own(tmp_path, server):
    # Removing it would stick: nothing brings it back.
    sso, _ = await _deploy(tmp_path)
    me, headers, browser = await _sign_in(sso, server.image("/rei.png", RED))
    async with _closing(browser):
        assert _source(me) == ("sso", "Authentik")
        sso.oidc.sync_picture = False
        me = (await browser.get("/api/auth/me", headers=headers)).json()
        assert _source(me) == ("upload", None)


async def test_with_the_provider_switched_off_the_provider_picture_is_the_account_s_own(tmp_path, server):
    sso, _ = await _deploy(tmp_path)
    me, headers, browser = await _sign_in(sso, server.image("/rei.png", RED))
    async with _closing(browser):
        sso.oidc.provider = replace(sso.oidc.provider, enabled=False)
        me = (await browser.get("/api/auth/me", headers=headers)).json()
        assert _source(me) == ("upload", None)


async def test_a_picture_from_another_issuer_is_the_account_s_own(tmp_path, server):
    # The configured provider would not bring back what another one sent.
    sso, _ = await _deploy(tmp_path)
    me, headers, browser = await _sign_in(sso, server.image("/rei.png", RED))
    async with _closing(browser):
        async with sso.sessions() as db:
            await db.execute(update(OidcIdentity).values(issuer="https://other.example.test"))
            await db.commit()
        me = (await browser.get("/api/auth/me", headers=headers)).json()
        assert _source(me) == ("upload", None)


async def test_another_account_s_provider_picture_does_not_make_an_upload_synced(tmp_path, server):
    # rei's provider picture and misaka's upload are the same picture.
    sso, admin = await _deploy(tmp_path)
    me, _, browser = await _sign_in(sso, server.image("/rei.png", RED))
    await browser.aclose()
    assert _source(me) == ("sso", "Authentik")
    async with sso.client() as http:
        await _upload(http, admin, RED)
        mine = (await http.get("/api/auth/me", headers=admin)).json()
    async with sso.sessions() as db:
        digests = (await db.execute(select(UserAvatar.sha256))).scalars().all()
    assert len(digests) == 2 and len(set(digests)) == 1, "the same picture"
    assert _source(mine) == ("upload", None)


async def test_without_oidc_me_and_its_schema_are_unchanged(tmp_path, server):
    sso = await deploy(tmp_path, registration=True, avatars=True, avatar_source=False)
    async with sso.client() as http:
        admin = await first_admin(http)
        me = (await http.get("/api/auth/me", headers=admin)).json()
    assert "avatar" in me
    assert "avatar_source" not in me and "avatar_sso_label" not in me
    schema = sso.app.openapi()
    ref = schema["paths"]["/api/auth/me"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    properties = schema["components"]["schemas"][ref["$ref"].rsplit("/", 1)[-1]]["properties"]
    assert "avatar" in properties
    assert "avatar_source" not in properties and "avatar_sso_label" not in properties
