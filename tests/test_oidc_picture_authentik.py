"""The provider's picture in the forms Authentik sends it: a ``data:`` URI
(its generated initials are SVG ones), a Gravatar URL (with Gravatar's
default image when the address has none), any other URL.

Through the sign-in routes, as in ``test_oidc_picture``.
"""

from __future__ import annotations

import base64
import logging

import pytest
from sqlalchemy import select

from inator_backend_kit.oidc.pictures import gravatar_without_default
from inator_backend_kit.outbound_targets import OutboundTargetPolicy

from _oidc_deploy import OidcIdentity
from _picture_server import BLUE, RED, noisy_png, picture_server, png
from test_oidc_picture import _closing, _colour, _deploy, _sign_in

pytestmark = pytest.mark.asyncio

LOGGER = "inator_backend_kit.oidc.pictures"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"><script>alert(1)</script><text>RA</text></svg>'
NO_NETWORK = {"picture_policy": OutboundTargetPolicy(), "picture_allow_http": False}


def data_uri(kind: str, data: bytes, *, encoding: str = ";base64") -> str:
    payload = base64.b64encode(data).decode() if encoding else data.decode("latin-1")
    return f"data:{kind}{encoding},{payload}"


@pytest.fixture
def server():
    with picture_server() as running:
        yield running


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


async def _stored_source(sso) -> str | None:
    async with sso.sessions() as db:
        return (await db.execute(select(OidcIdentity.picture_url))).scalar_one()


async def test_a_data_picture_is_read_without_any_connection(tmp_path):
    # The default policy refuses loopback and http: a fetch would fail.
    sso, _ = await _deploy(tmp_path, **NO_NETWORK)
    uri = data_uri("image/png", noisy_png(RED))
    assert len(uri) > 2048
    me, headers, browser = await _sign_in(sso, uri)
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "red"
    # The identity keeps a fingerprint that fits its column, not the URI.
    source = await _stored_source(sso)
    assert source.startswith("data:image/png;sha256=") and len(source) <= 2048


async def test_a_changed_data_picture_replaces_the_provider_one(tmp_path):
    sso, _ = await _deploy(tmp_path, **NO_NETWORK)
    await (await _sign_in(sso, data_uri("image/png", png(RED))))[2].aclose()
    me, headers, browser = await _sign_in(sso, data_uri("image/png", png(BLUE)))
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "blue"


@pytest.mark.parametrize(("kind", "fmt"), [("image/jpeg", "JPEG"), ("image/webp", "WEBP"), ("image/gif", "GIF")])
async def test_every_data_picture_type_is_taken(tmp_path, kind, fmt):
    sso, _ = await _deploy(tmp_path, **NO_NETWORK)
    me, headers, browser = await _sign_in(sso, data_uri(kind, png(RED, fmt=fmt)))
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "red"


async def test_a_remote_gif_is_its_first_frame(tmp_path, server):
    sso, _ = await _deploy(tmp_path)
    server.routes["/me.gif"] = (200, {"Content-Type": "image/gif"}, png(BLUE, fmt="GIF"))
    me, headers, browser = await _sign_in(sso, server.url("/me.gif"))
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "blue"


async def test_svg_initials_are_no_picture(tmp_path, caplog):
    sso, _ = await _deploy(tmp_path, **NO_NETWORK)
    await (await _sign_in(sso, data_uri("image/png", png(RED))))[2].aclose()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        me, headers, browser = await _sign_in(sso, data_uri("image/svg+xml", SVG))
    async with _closing(browser):
        # Like a sign-in without a picture: the avatar stays, nothing is wrong.
        assert await _colour(browser, headers, me) == "red"
    assert _warnings(caplog) == []
    assert any("SVG" in r.getMessage() for r in caplog.records)


async def test_an_svg_answer_is_no_picture(tmp_path, server, caplog):
    sso, _ = await _deploy(tmp_path)
    server.routes["/initials"] = (200, {"Content-Type": "image/svg+xml"}, SVG)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        me, _, browser = await _sign_in(sso, server.url("/initials"))
    await browser.aclose()
    assert me["avatar"] is None
    assert _warnings(caplog) == []
    assert server.hits["/initials"] == 1


@pytest.mark.parametrize(
    ("picture", "says", "options"),
    [
        (data_uri("text/html", b"<p>hi</p>"), "not taken", {}),
        (data_uri("image/png", png(RED), encoding=""), "base64", {}),
        ("data:image/png;base64,%%%not-base64%%%", "base64", {}),
        (data_uri("image/png", b"\x89PNG\r\n\x1a\n not really" * 20), "not a picture", {}),
        (data_uri("image/png", noisy_png(RED)), "larger", {"picture_max_bytes": 2000}),
        ("data:image/png;base64", "without data", {}),
    ],
    ids=["html", "not base64", "bad base64", "junk", "too large", "no comma"],
)
async def test_a_refused_data_picture_still_signs_in(tmp_path, caplog, picture, says, options):
    sso, _ = await _deploy(tmp_path, **NO_NETWORK, **options)
    with caplog.at_level(logging.WARNING):
        me, _, browser = await _sign_in(sso, picture)
    await browser.aclose()
    assert me["avatar"] is None
    warnings = _warnings(caplog)
    assert any(says in w for w in warnings), warnings
    # The picture itself is never logged.
    payload = picture.partition(",")[2][:24]
    assert not payload or not any(payload in w for w in warnings), warnings


async def _gravatar(tmp_path, server):
    async def resolve(host: str, port: int) -> list[str]:
        assert host == "www.gravatar.com"
        return ["127.0.0.1"]

    sso, _ = await _deploy(tmp_path, picture_resolve=resolve)
    base = f"http://www.gravatar.com:{server.port}"
    return sso, base


async def test_a_gravatar_is_asked_for_a_404_instead_of_its_default(tmp_path, server):
    sso, base = await _gravatar(tmp_path, server)
    server.image("/avatar/abc", BLUE)
    me, headers, browser = await _sign_in(sso, f"{base}/avatar/abc?s=80&d=identicon")
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "blue"
    asked = server.paths_seen[-1]
    assert "d=404" in asked and "s=80" in asked and "identicon" not in asked
    assert server.headers_seen[-1]["host"] == f"www.gravatar.com:{server.port}"


async def test_an_address_without_a_gravatar_is_no_picture(tmp_path, server, caplog):
    sso, base = await _gravatar(tmp_path, server)
    await (await _sign_in(sso, data_uri("image/png", png(RED))))[2].aclose()
    server.routes["/avatar/none"] = (404, {}, b"")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        me, headers, browser = await _sign_in(sso, f"{base}/avatar/none?default=mp")
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "red"
    assert _warnings(caplog) == []
    assert "d=404" in server.paths_seen[-1] and "mp" not in server.paths_seen[-1]


async def test_only_gravatar_urls_are_rewritten():
    assert gravatar_without_default("https://example.org/a.png?d=x") == "https://example.org/a.png?d=x"
    assert (
        gravatar_without_default("https://secure.gravatar.com/avatar/h?size=158&default=retro")
        == "https://secure.gravatar.com/avatar/h?size=158&d=404"
    )
    assert gravatar_without_default("https://gravatar.com/avatar/h") == "https://gravatar.com/avatar/h?d=404"


async def test_an_address_without_a_gravatar_is_asked_once_a_day(tmp_path, server, monkeypatch):
    from inator_backend_kit.oidc import pictures

    sso, base = await _gravatar(tmp_path, server)
    server.routes["/avatar/none"] = (404, {}, b"")
    url = f"{base}/avatar/none"
    for _ in range(2):
        await (await _sign_in(sso, url))[2].aclose()
    assert server.hits["/avatar/none"] == 1
    # The next day it is asked again: the address may have a Gravatar now.
    today = pictures._day()
    monkeypatch.setattr(pictures, "_day", lambda: today + 1)
    server.image("/avatar/none", BLUE)
    me, headers, browser = await _sign_in(sso, url)
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "blue"
    assert server.hits["/avatar/none"] == 2


async def test_no_gravatar_keeps_the_provider_avatar_the_provider_s(tmp_path, server):
    # A provider avatar already shown stays the provider's after a "no
    # picture" answer: a later picture still replaces it.
    sso, base = await _gravatar(tmp_path, server)
    server.image("/avatar/a", RED)
    await (await _sign_in(sso, f"{base}/avatar/a"))[2].aclose()
    server.routes["/avatar/a"] = (404, {}, b"")
    await (await _sign_in(sso, f"{base}/avatar/a"))[2].aclose()
    assert server.hits["/avatar/a"] == 1  # Same URL as the stored picture: not asked.
    # An unknown Gravatar path answers 404: no picture, remembered.
    await (await _sign_in(sso, f"{base}/avatar/gone"))[2].aclose()
    server.image("/avatar/b", BLUE)
    me, headers, browser = await _sign_in(sso, f"{base}/avatar/b")
    async with _closing(browser):
        assert await _colour(browser, headers, me) == "blue"
