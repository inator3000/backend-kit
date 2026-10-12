"""The API docs switch: one setting, on by default, that really closes the docs pages.

Six applications each carried their own ``ENABLE_API_DOCS`` toggle with
different spellings (``on`` worked in four, was ignored in two), and the
docs pages they kept were blank because the kit's Content-Security-Policy
blocks the CDN Swagger UI and ReDoc load from.
"""

from __future__ import annotations

from fastapi import APIRouter, FastAPI
import httpx
import pytest

from inator_backend_kit import (
    API_DOCS_CONTENT_SECURITY_POLICY,
    DeliveryConfig,
    api_docs_enabled,
    setup_inator_app,
)
from inator_backend_kit.wiring import AuthBundle


async def _no_db():
    if False:
        yield None


def _app(**options) -> FastAPI:
    empty = APIRouter()
    app = FastAPI()

    @app.get("/api/things")
    async def things() -> dict[str, int]:
        return {"count": 0}

    setup_inator_app(
        app,
        auth=AuthBundle(empty, empty, empty),
        get_db=_no_db,
        invite_model=object,
        log_prefix="[test]",
        static_dir="/nonexistent-static-root",
        delivery=DeliveryConfig(content_security_policy="default-src 'self'"),
        **options,
    )
    return app


async def _get(app: FastAPI, path: str) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://app.test"
    ) as client:
        return await client.get(path)


@pytest.mark.asyncio
async def test_docs_are_served_by_default_and_can_load_their_assets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ENABLE_API_DOCS", raising=False)
    app = _app()

    schema = await _get(app, "/openapi.json")
    assert schema.status_code == 200
    assert "/api/things" in schema.json()["paths"]
    for page in ("/docs", "/redoc"):
        answer = await _get(app, page)
        assert answer.status_code == 200
        assert answer.headers["content-security-policy"] == (
            API_DOCS_CONTENT_SECURITY_POLICY
        )
    # Every other answer keeps the application's own policy.
    things = await _get(app, "/api/things")
    assert things.headers["content-security-policy"] == "default-src 'self'"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["0", "false", "off", "No", ""])
async def test_the_environment_switch_closes_the_pages_but_not_the_document(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    # ci-kit's deploy smoke requires /openapi.json = 200 from every app, and
    # the apps that had this switch documented it as "pages only".
    monkeypatch.setenv("ENABLE_API_DOCS", value)
    app = _app()

    for path in ("/docs", "/redoc", "/docs/oauth2-redirect"):
        answer = await _get(app, path)
        assert answer.status_code == 404, (path, answer.status_code)
    schema = await _get(app, "/openapi.json")
    assert schema.status_code == 200
    assert "/api/things" in schema.json()["paths"]


@pytest.mark.asyncio
async def test_an_explicit_argument_wins_over_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENABLE_API_DOCS", "true")

    assert (await _get(_app(api_docs=False), "/docs")).status_code == 404


def test_an_unreadable_switch_refuses_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_API_DOCS", "maybe")

    with pytest.raises(RuntimeError, match="ENABLE_API_DOCS"):
        _app()
    assert api_docs_enabled({}) is True
    assert api_docs_enabled({"ENABLE_API_DOCS": " "}) is False


# Health #111 (Rei): FastAPI's pages load swagger-ui-dist@5 and redoc@2, floating
# majors without Subresource Integrity, under a policy that runs scripts from
# the CDN on the application's origin. Docs are on by default fleet-wide.
@pytest.mark.asyncio
async def test_every_asset_a_docs_page_loads_is_pinned_and_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import re

    monkeypatch.delenv("ENABLE_API_DOCS", raising=False)
    app = _app()
    for page in ("/docs", "/redoc"):
        html = (await _get(app, page)).text
        tags = re.findall(r"<(?:script|link)\b[^>]*>", html)
        external = [tag for tag in tags if re.search(r'(?:src|href)="https?://', tag)]
        loaded = [tag for tag in external if "<script" in tag or 'rel="stylesheet"' in tag]
        assert loaded, page
        for tag in loaded:
            url = re.search(r'(?:src|href)="([^"]+)"', tag).group(1)
            assert re.search(r"@\d+\.\d+\.\d+/", url), (page, url)
            assert re.search(r'integrity="sha384-[A-Za-z0-9+/]{64}"', tag), (page, tag)
            assert 'crossorigin="anonymous"' in tag, (page, tag)
        assert "fonts.googleapis.com" not in html, page
