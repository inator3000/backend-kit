from __future__ import annotations

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.responses import (
    HTMLResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)

from inator_backend_kit.delivery import (
    DEFAULT_INATOR_SPA_CONTENT_SECURITY_POLICY,
    DEFAULT_INATOR_SPA_PERMISSIONS_POLICY,
    DeliveryConfig,
    inator_spa_delivery,
    install_delivery_hardening,
    production_spa_delivery,
)
from inator_backend_kit.app import setup_inator_app
from inator_backend_kit.wiring import AuthBundle


def _delivery_app(config: DeliveryConfig | None = None) -> FastAPI:
    app = FastAPI()

    @app.get("/")
    async def index() -> HTMLResponse:
        return HTMLResponse("<main>" + ("compress me " * 100) + "</main>")

    @app.get("/assets/app.abc123.js")
    async def asset() -> PlainTextResponse:
        return PlainTextResponse("const value = 1;" * 100)

    @app.get("/api/value")
    async def api_value() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/partial")
    async def partial() -> Response:
        return Response(
            b"partial response" * 100,
            status_code=206,
            headers={"Content-Range": "bytes 0-99/1000"},
        )

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        async def chunks():
            yield b"first " * 100
            yield b"second " * 100

        return StreamingResponse(chunks(), media_type="text/plain")

    @app.get("/photo.jpg")
    async def photo() -> Response:
        return Response(
            b"\xff\xd8" + (b"already compressed" * 100),
            media_type="image/jpeg",
        )

    install_delivery_hardening(app, config)
    return app


@pytest.mark.asyncio
async def test_delivery_compresses_and_caches_spa_responses() -> None:
    transport = httpx.ASGITransport(app=_delivery_app())
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"Accept-Encoding": "gzip"},
    ) as client:
        html = await client.get("/")
        asset = await client.get("/assets/app.abc123.js")
        api = await client.get("/api/value")

    assert html.headers["content-encoding"] == "gzip"
    assert html.headers["cache-control"] == "no-cache"
    assert asset.headers["content-encoding"] == "gzip"
    assert asset.headers["cache-control"] == ("public, max-age=31536000, immutable")
    assert asset.headers["vary"] == "Accept-Encoding"
    assert "cache-control" not in api.headers
    assert html.headers["vary"] == "Accept-Encoding"


@pytest.mark.asyncio
async def test_delivery_never_compresses_range_or_partial_responses() -> None:
    transport = httpx.ASGITransport(app=_delivery_app())
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"Accept-Encoding": "gzip"},
    ) as client:
        ranged = await client.get(
            "/assets/app.abc123.js",
            headers={"Range": "bytes=0-9"},
        )
        partial = await client.get("/partial")

    assert "content-encoding" not in ranged.headers
    assert "content-encoding" not in partial.headers
    assert partial.headers["content-range"] == "bytes 0-99/1000"


@pytest.mark.asyncio
async def test_delivery_compresses_streams_without_starlette_responder_internals() -> (
    None
):
    transport = httpx.ASGITransport(app=_delivery_app())
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"Accept-Encoding": "gzip"},
    ) as client:
        response = await client.get("/stream")

    assert response.headers["content-encoding"] == "gzip"
    assert response.content == (b"first " * 100) + (b"second " * 100)


@pytest.mark.asyncio
async def test_delivery_respects_gzip_quality_and_skips_precompressed_media() -> None:
    transport = httpx.ASGITransport(app=_delivery_app())
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        rejected = await client.get(
            "/",
            headers={"Accept-Encoding": "br, gzip;q=0"},
        )
        photo = await client.get(
            "/photo.jpg",
            headers={"Accept-Encoding": "gzip"},
        )

    assert "content-encoding" not in rejected.headers
    assert "content-encoding" not in photo.headers


@pytest.mark.asyncio
async def test_delivery_does_not_immutably_cache_asset_errors() -> None:
    transport = httpx.ASGITransport(app=_delivery_app())
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        response = await client.get("/assets/missing.js")

    assert response.status_code == 404
    assert "cache-control" not in response.headers


@pytest.mark.asyncio
async def test_delivery_applies_safe_headers_without_implicit_hsts_or_csp() -> None:
    transport = httpx.ASGITransport(app=_delivery_app())
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        response = await client.get("/api/value")

    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert "permissions-policy" not in response.headers
    assert "strict-transport-security" not in response.headers
    assert "content-security-policy" not in response.headers


@pytest.mark.asyncio
async def test_delivery_preserves_route_specific_headers() -> None:
    app = FastAPI()

    @app.get("/")
    async def index() -> HTMLResponse:
        return HTMLResponse(
            "custom",
            headers={
                "Cache-Control": "no-store",
                "X-Frame-Options": "SAMEORIGIN",
            },
        )

    install_delivery_hardening(app)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        response = await client.get("/")

    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-frame-options"] == "SAMEORIGIN"


def test_production_spa_delivery_builds_explicit_https_policy() -> None:
    config = production_spa_delivery(
        content_security_policy="default-src 'self'",
        include_subdomains=True,
        preload_hsts=True,
        permissions_policy="camera=(), microphone=()",
    )

    assert config.content_security_policy == "default-src 'self'"
    assert config.permissions_policy == "camera=(), microphone=()"
    assert config.strict_transport_security == (
        "max-age=31536000; includeSubDomains; preload"
    )


def test_inator_spa_delivery_builds_canonical_browser_policy() -> None:
    config = inator_spa_delivery()

    assert config.content_security_policy == DEFAULT_INATOR_SPA_CONTENT_SECURITY_POLICY
    assert config.permissions_policy == DEFAULT_INATOR_SPA_PERMISSIONS_POLICY
    assert config.strict_transport_security == "max-age=31536000"


def test_inator_spa_delivery_allows_explicit_policy_overrides() -> None:
    config = inator_spa_delivery(
        content_security_policy="default-src 'none'",
        permissions_policy="camera=(self)",
        gzip_minimum_size=1024,
    )

    assert config.content_security_policy == "default-src 'none'"
    assert config.permissions_policy == "camera=(self)"
    assert config.gzip_minimum_size == 1024


def test_delivery_configuration_rejects_invalid_values() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        DeliveryConfig(gzip_minimum_size=-1)
    with pytest.raises(ValueError, match="between 1 and 9"):
        DeliveryConfig(gzip_compresslevel=0)
    with pytest.raises(ValueError, match="start and end"):
        DeliveryConfig(immutable_asset_prefixes=("assets",))
    with pytest.raises(ValueError, match="include_subdomains"):
        production_spa_delivery(
            content_security_policy="default-src 'self'",
            preload_hsts=True,
        )


@pytest.mark.asyncio
async def test_setup_serves_compressed_static_files_and_preserves_ranges(
    tmp_path,
) -> None:
    root = tmp_path / "static"
    assets = root / "assets"
    assets.mkdir(parents=True)
    (root / "index.html").write_text("<main>SPA</main>", encoding="utf-8")
    source = ("export const value = 1;\n" * 200).encode()
    (assets / "app.abc123.js").write_bytes(source)

    async def get_db():
        if False:
            yield None

    empty_router = APIRouter()
    app = FastAPI()
    setup_inator_app(
        app,
        auth=AuthBundle(empty_router, empty_router, empty_router),
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        static_dir=root,
        delivery=DeliveryConfig(),
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"Accept-Encoding": "gzip"},
    ) as client:
        compressed = await client.get("/assets/app.abc123.js")
        ranged = await client.get(
            "/assets/app.abc123.js",
            headers={"Range": "bytes=0-9"},
        )
        conditional = await client.get(
            "/assets/app.abc123.js",
            headers={"If-None-Match": compressed.headers["etag"]},
        )

    assert compressed.status_code == 200
    assert compressed.headers["content-encoding"] == "gzip"
    assert compressed.content == source
    assert ranged.status_code == 206
    assert "content-encoding" not in ranged.headers
    assert ranged.headers["content-range"].startswith("bytes 0-9/")
    assert ranged.content == source[:10]
    assert conditional.status_code == 304
    assert conditional.headers["cache-control"] == (
        "public, max-age=31536000, immutable"
    )
    assert "Accept-Encoding" in conditional.headers["vary"]
