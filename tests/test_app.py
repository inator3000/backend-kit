from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, FastAPI, HTTPException, Response
from pydantic import Field
import httpx
import pytest
from sqlalchemy.exc import OperationalError

from inator_backend_kit.app import (
    _normalize_cors_origins,
    _static_directory_within,
    _static_file_within,
    setup_inator_app,
)
from inator_backend_kit import app as app_module
from inator_backend_kit.delivery import DeliveryConfig
from inator_backend_kit.readiness import NotReady
from inator_backend_kit.request_body_limits import RequestBodyLimits
from inator_backend_kit.validation import StrictRequestModel
from inator_backend_kit.wiring import AuthBundle


_KIT_DEFAULT: Any = object()


def _app_with_db(
    get_db: Callable[..., Any],
    *,
    cors_origins: tuple[str, ...] = (),
    delivery: DeliveryConfig | None = None,
    readiness_checks: tuple[Callable[..., Any], ...] = (),
    request_body_limits: RequestBodyLimits | None = _KIT_DEFAULT,
) -> FastAPI:
    empty_router = APIRouter()
    app = FastAPI()

    @app.post("/api/echo")
    async def echo(payload: list[int]) -> dict[str, int]:
        return {"items": len(payload)}
    setup_inator_app(
        app,
        auth=AuthBundle(empty_router, empty_router, empty_router),
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        cors_origins=cors_origins,
        delivery=delivery,
        readiness_checks=readiness_checks,
        **(
            {}
            if request_body_limits is _KIT_DEFAULT
            else {"request_body_limits": request_body_limits}
        ),
    )
    return app


def test_health_exposes_a_typed_success_response() -> None:
    async def get_db():
        if False:
            yield None

    schema = _app_with_db(get_db).openapi()
    response = schema["paths"]["/api/health"]["get"]["responses"]["200"]

    assert response["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/HealthResponse"
    }
    assert schema["components"]["schemas"]["HealthResponse"]["properties"]["ok"] == {
        "const": True,
        "default": True,
        "title": "Ok",
        "type": "boolean",
    }


@pytest.mark.asyncio
async def test_invite_seed_is_composed_with_a_custom_lifespan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    session = object()

    @asynccontextmanager
    async def custom_lifespan(_app: FastAPI):
        events.append("resources-started")
        yield {"resource": "ready"}
        events.append("resources-stopped")

    async def get_db():
        yield session

    async def seed(db, _model, *, log_prefix: str, expires_in: str):
        assert db is session
        assert expires_in == "7d"
        assert log_prefix == "[test]"
        events.append("invite-seeded")

    monkeypatch.setattr(app_module, "_ensure_first_invite", seed)
    app = FastAPI(lifespan=custom_lifespan)
    empty_router = APIRouter()
    setup_inator_app(
        app,
        auth=AuthBundle(empty_router, empty_router, empty_router),
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
    )

    async with app.router.lifespan_context(app) as state:
        assert state == {"resource": "ready"}
        events.append("serving")

    assert events == [
        "resources-started",
        "invite-seeded",
        "serving",
        "resources-stopped",
    ]


@pytest.mark.asyncio
async def test_readiness_checks_database_connectivity() -> None:
    class HealthySession:
        statement: str | None = None

        async def execute(self, statement) -> None:
            self.statement = str(statement)

    session = HealthySession()

    async def get_db():
        yield session

    transport = httpx.ASGITransport(app=_app_with_db(get_db))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        response = await client.get("/api/ready")

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert session.statement == "SELECT 1"


@pytest.mark.asyncio
async def test_readiness_returns_503_for_sqlalchemy_error() -> None:
    class UnavailableSession:
        async def execute(self, _statement) -> None:
            raise OperationalError(
                "SELECT 1",
                {},
                RuntimeError("database unavailable"),
            )

    async def get_db():
        yield UnavailableSession()

    transport = httpx.ASGITransport(app=_app_with_db(get_db))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        response = await client.get("/api/ready")

    assert response.status_code == 503
    assert response.json() == {"ok": False}


@pytest.mark.asyncio
async def test_readiness_runs_application_contributors() -> None:
    calls: list[object] = []

    class HealthySession:
        async def execute(self, _statement) -> None:
            return None

    session = HealthySession()

    async def get_db():
        yield session

    async def schema_is_current(db) -> bool:
        calls.append(db)
        return True

    transport = httpx.ASGITransport(
        app=_app_with_db(get_db, readiness_checks=(schema_is_current,))
    )
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        response = await client.get("/api/ready")

    assert response.status_code == 200
    assert calls == [session]


@pytest.mark.asyncio
async def test_readiness_fails_closed_when_contributor_is_false() -> None:
    class HealthySession:
        async def execute(self, _statement) -> None:
            return None

    async def get_db():
        yield HealthySession()

    async def schema_is_current(_db) -> bool:
        return False

    transport = httpx.ASGITransport(
        app=_app_with_db(get_db, readiness_checks=(schema_is_current,))
    )
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        response = await client.get("/api/ready")

    assert response.status_code == 503
    assert response.json() == {"ok": False}


@pytest.mark.asyncio
async def test_readiness_reports_the_contributors_reason_while_liveness_stays_up() -> None:
    """A check that returns NotReady explains the 503; /api/health is untouched.

    Whoever reads the /api/ready body can tell "disk below reserve" from
    "database down" without shell access, while the orchestrator must not
    restart the process for it: the running instance still serves reads.
    """

    class HealthySession:
        async def execute(self, _statement) -> None:
            return None

    async def get_db():
        yield HealthySession()

    async def store_has_room(_db) -> NotReady | None:
        return NotReady("insufficient_storage: free disk space is below the reserve")

    transport = httpx.ASGITransport(
        app=_app_with_db(get_db, readiness_checks=(store_has_room,))
    )
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        ready = await client.get("/api/ready")
        health = await client.get("/api/health")

    assert ready.status_code == 503
    assert ready.json() == {
        "ok": False,
        "reason": "insufficient_storage: free disk space is below the reserve",
    }
    assert health.status_code == 200
    assert health.json() == {"ok": True}


def test_not_ready_requires_a_reason() -> None:
    with pytest.raises(ValueError):
        NotReady("")
    with pytest.raises(ValueError):
        NotReady(" padded ")
    with pytest.raises(TypeError):
        NotReady(None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_readiness_fails_closed_when_contributor_raises() -> None:
    class HealthySession:
        async def execute(self, _statement) -> None:
            return None

    async def get_db():
        yield HealthySession()

    async def broken_contract(_db) -> bool:
        raise RuntimeError("invalid application readiness contract")

    transport = httpx.ASGITransport(
        app=_app_with_db(get_db, readiness_checks=(broken_contract,))
    )
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        response = await client.get("/api/ready")

    assert response.status_code == 503
    assert response.json() == {"ok": False}


@pytest.mark.asyncio
async def test_cors_is_disabled_by_default_for_same_origin_apps() -> None:
    async def get_db():
        if False:
            yield None

    transport = httpx.ASGITransport(app=_app_with_db(get_db))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        response = await client.get(
            "/api/health",
            headers={"Origin": "https://untrusted.example"},
        )
        preflight = await client.options(
            "/api/health",
            headers={
                "Origin": "https://untrusted.example",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "Authorization",
            },
        )

    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers
    assert preflight.status_code == 405
    assert "access-control-allow-origin" not in preflight.headers


@pytest.mark.asyncio
async def test_cors_allows_only_explicit_exact_origins() -> None:
    async def get_db():
        if False:
            yield None

    transport = httpx.ASGITransport(
        app=_app_with_db(
            get_db,
            cors_origins=("https://money.example",),
        )
    )
    preflight_headers = {
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "Authorization,X-API-Token",
    }
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        trusted = await client.options(
            "/api/health",
            headers={"Origin": "https://money.example", **preflight_headers},
        )
        untrusted = await client.options(
            "/api/health",
            headers={"Origin": "https://untrusted.example", **preflight_headers},
        )

    assert trusted.status_code == 200
    assert trusted.headers["access-control-allow-origin"] == "https://money.example"
    assert trusted.headers["access-control-allow-credentials"] == "true"
    assert "access-control-allow-origin" not in untrusted.headers


def test_cors_rejects_wildcards_and_non_origin_urls() -> None:
    with pytest.raises(ValueError, match="Wildcard CORS"):
        _normalize_cors_origins(("*",))

    for invalid in (
        "https://money.example/",
        "https://money.example/path",
        "https://user:secret@money.example",
        "file://money.example",
        " https://money.example",
    ):
        with pytest.raises(ValueError):
            _normalize_cors_origins((invalid,))

    with pytest.raises(TypeError, match="sequence"):
        _normalize_cors_origins("https://money.example")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_app_setup_can_enable_delivery_hardening() -> None:
    async def get_db():
        if False:
            yield None

    transport = httpx.ASGITransport(
        app=_app_with_db(
            get_db,
            delivery=DeliveryConfig(gzip_minimum_size=1),
        )
    )
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"Accept-Encoding": "gzip"},
    ) as client:
        response = await client.get("/api/health")

    assert response.headers["content-encoding"] == "gzip"
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.asyncio
async def test_request_bodies_are_capped_by_default() -> None:
    async def get_db():
        if False:
            yield None

    # 2 MiB on an anonymous route: without a cap the app buffered it, parsed
    # it and echoed it back in a 422 (movieinator A-P2-1).
    body = b"[" + b"1," * (1024 * 1024) + b"1]"
    transport = httpx.ASGITransport(app=_app_with_db(get_db))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/echo", content=body, headers={"Content-Type": "application/json"}
        )

    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "request_body_too_large"
    assert len(response.content) < 1024


@pytest.mark.asyncio
async def test_request_body_cap_can_be_turned_off() -> None:
    async def get_db():
        if False:
            yield None

    # An application with its own admission layer (healthinator) opts out.
    body = b"[" + b"1," * (1024 * 1024) + b"1]"
    transport = httpx.ASGITransport(
        app=_app_with_db(get_db, request_body_limits=None)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/echo", content=body, headers={"Content-Type": "application/json"}
        )

    assert response.status_code == 200
    assert response.json() == {"items": 1024 * 1024 + 1}


@pytest.mark.asyncio
async def test_app_setup_body_limit_refusals_keep_cors_and_security_headers() -> None:
    async def get_db():
        if False:
            yield None

    transport = httpx.ASGITransport(
        app=_app_with_db(
            get_db,
            cors_origins=("https://money.example",),
            delivery=DeliveryConfig(),
            request_body_limits=RequestBodyLimits(default_max_bytes=64),
        )
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/echo",
            content=b"[" + b"1," * 64 + b"1]",
            headers={
                "Content-Type": "application/json",
                "Origin": "https://money.example",
            },
        )

    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "request_body_too_large"
    assert response.headers["access-control-allow-origin"] == "https://money.example"
    assert response.headers["x-content-type-options"] == "nosniff"

    # A malformed Content-Length is refused by the middleware itself, before
    # the application runs; it must still sit inside CORS and delivery.
    messages: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"[]", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    await transport.app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/echo",
            "raw_path": b"/api/echo",
            "root_path": "",
            "query_string": b"",
            "headers": [
                (b"content-length", b"abc"),
                (b"origin", b"https://money.example"),
            ],
            "server": ("test", 80),
            "client": ("client", 1234),
        },
        receive,
        send,
    )
    start = next(m for m in messages if m["type"] == "http.response.start")
    raw_headers = dict(start["headers"])
    assert start["status"] == 400
    assert raw_headers[b"access-control-allow-origin"] == b"https://money.example"
    assert raw_headers[b"x-content-type-options"] == b"nosniff"


def test_static_file_resolution_stays_inside_spa_root(tmp_path: Path) -> None:
    root = (tmp_path / "static").resolve()
    root.mkdir()
    asset = root / "assets" / "app.js"
    asset.parent.mkdir()
    asset.write_text("console.log('ok')", encoding="utf-8")
    sibling = tmp_path / "secret.txt"
    sibling.write_text("not public", encoding="utf-8")

    assert _static_file_within(root, "assets/app.js") == asset
    assert _static_file_within(root, "../secret.txt") is None
    assert _static_file_within(root, str(sibling)) is None


def test_static_file_resolution_rejects_symlink_escape(tmp_path: Path) -> None:
    root = (tmp_path / "static").resolve()
    root.mkdir()
    sibling = tmp_path / "secret.txt"
    sibling.write_text("not public", encoding="utf-8")
    (root / "linked-secret").symlink_to(sibling)

    assert _static_file_within(root, "linked-secret") is None


def test_static_directory_resolution_rejects_symlink_escape(tmp_path: Path) -> None:
    root = (tmp_path / "static").resolve()
    root.mkdir()
    sibling = tmp_path / "external-assets"
    sibling.mkdir()
    (root / "assets").symlink_to(sibling, target_is_directory=True)

    assert _static_directory_within(root, "assets") is None


@pytest.mark.asyncio
async def test_spa_route_never_serves_a_sibling_file(tmp_path: Path) -> None:
    root = tmp_path / "static"
    root.mkdir()
    index = root / "index.html"
    index.write_text("SPA", encoding="utf-8")
    sibling = tmp_path / "secret.txt"
    sibling.write_text("not public", encoding="utf-8")
    empty_router = APIRouter()
    auth = AuthBundle(empty_router, empty_router, empty_router)

    async def get_db():
        if False:
            yield None

    app = FastAPI()
    setup_inator_app(
        app,
        auth=auth,
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        static_dir=root,
    )
    fallback = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", None) == "/{full_path:path}"
    )

    response = await fallback("../secret.txt")

    assert Path(response.path) == index


@pytest.mark.asyncio
async def test_spa_fallback_never_masks_unknown_api_get(tmp_path: Path) -> None:
    root = tmp_path / "static"
    root.mkdir()
    (root / "index.html").write_text("SPA", encoding="utf-8")
    empty_router = APIRouter()
    auth = AuthBundle(empty_router, empty_router, empty_router)

    async def get_db():
        if False:
            yield None

    app = FastAPI()
    setup_inator_app(
        app,
        auth=auth,
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        static_dir=root,
    )
    fallback = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", None) == "/{full_path:path}"
    )

    with pytest.raises(HTTPException) as exc_info:
        await fallback("api/not-a-real-route")

    assert exc_info.value.status_code == 404


def test_spa_fallback_is_not_registered_for_symlinked_index(tmp_path: Path) -> None:
    root = tmp_path / "static"
    root.mkdir()
    sibling = tmp_path / "secret.txt"
    sibling.write_text("not public", encoding="utf-8")
    (root / "index.html").symlink_to(sibling)
    empty_router = APIRouter()
    auth = AuthBundle(empty_router, empty_router, empty_router)

    async def get_db():
        if False:
            yield None

    app = FastAPI()
    setup_inator_app(
        app,
        auth=auth,
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        static_dir=root,
    )

    assert all(
        getattr(route, "path", None) != "/{full_path:path}" for route in app.routes
    )


@pytest.mark.asyncio
async def test_spa_answers_head_like_get_without_claiming_api_paths(
    tmp_path: Path,
) -> None:
    root = tmp_path / "static"
    root.mkdir()
    (root / "index.html").write_text("<!doctype html>SPA", encoding="utf-8")
    empty_router = APIRouter()
    auth = AuthBundle(empty_router, empty_router, empty_router)

    async def get_db():
        # No database: readiness answers 503, the same for GET and HEAD.
        yield None

    app = FastAPI()

    @app.get("/api/items")
    async def items() -> list[str]:
        return []

    setup_inator_app(
        app,
        auth=auth,
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        static_dir=root,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        get_root = await client.get("/")
        head_root = await client.head("/")
        head_client_route = await client.head("/stream")
        head_api_route = await client.head("/api/items")
        get_unknown_api = await client.get("/api/not-a-real-route")
        head_health = await client.head("/api/health")
        get_ready = await client.get("/api/ready")
        head_ready = await client.head("/api/ready")

    assert get_root.status_code == 200
    assert head_root.status_code == 200
    assert head_root.content == b""
    assert head_root.headers["content-length"] == get_root.headers["content-length"]
    assert head_client_route.status_code == 200
    # The API keeps its own answers: an application's GET-only route refuses
    # HEAD with 405 rather than the fallback's 404, and an unknown API path
    # stays 404.
    assert head_api_route.status_code == 405
    assert get_unknown_api.status_code == 404
    assert get_unknown_api.json() == {"detail": "Not Found"}
    # The kit's probe endpoints answer HEAD as monitors send it.
    assert head_health.status_code == 200
    assert head_ready.status_code == get_ready.status_code
    paths = app.openapi()["paths"]
    assert "/{full_path}" not in paths
    assert set(paths["/api/health"]) == {"get"}


class _Credentials(StrictRequestModel):
    login: str
    password: str = Field(max_length=72)


@pytest.mark.asyncio
async def test_validation_errors_never_echo_the_submitted_values() -> None:
    empty_router = APIRouter()
    app = FastAPI()

    @app.post("/api/sign-in")
    async def sign_in(credentials: _Credentials) -> dict[str, str]:
        return {"login": credentials.login}

    async def get_db():
        if False:
            yield None

    setup_inator_app(
        app,
        auth=AuthBundle(empty_router, empty_router, empty_router),
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
    )
    password = "correct-horse-battery-staple-" * 4
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/sign-in",
            json={"login": "misaka", "password": password},
        )

    assert response.status_code == 422
    assert "correct-horse" not in response.text
    [error] = response.json()["detail"]
    assert error["loc"] == ["body", "password"]
    assert error["type"] == "string_too_long"
    assert error["msg"]


class _Rating(StrictRequestModel):
    rating: int


@pytest.mark.asyncio
@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
async def test_non_finite_json_numbers_are_a_422_not_a_500(literal: str) -> None:
    # FastAPI's default handler put the float into ``input``, and encoding
    # it failed, so a JSON NaN ended in a 500 (movieinator B-P3-1).
    empty_router = APIRouter()
    app = FastAPI()

    @app.patch("/api/library/1")
    async def rate(payload: _Rating) -> dict[str, int]:
        return {"rating": payload.rating}

    async def get_db():
        if False:
            yield None

    setup_inator_app(
        app,
        auth=AuthBundle(empty_router, empty_router, empty_router),
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.patch(
            "/api/library/1",
            content='{"rating": %s}' % literal,
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == 422
    assert [error["loc"] for error in response.json()["detail"]] == [
        ["body", "rating"]
    ]


@pytest.mark.asyncio
async def test_api_responses_are_not_stored_by_browsers_or_proxies(
    tmp_path: Path,
) -> None:
    root = tmp_path / "static"
    root.mkdir()
    (root / "index.html").write_text("<!doctype html>SPA", encoding="utf-8")
    empty_router = APIRouter()

    async def get_db():
        yield None

    app = FastAPI()

    @app.get("/api/balances")
    async def balances() -> dict[str, int]:
        return {"usd": 1200}

    @app.get("/api/public-rates")
    async def public_rates(response: Response) -> dict[str, int]:
        response.headers["Cache-Control"] = "public, max-age=60"
        return {"eur": 1}

    @app.post("/api/echo")
    async def echo(payload: list[int]) -> dict[str, int]:
        return {"items": len(payload)}

    setup_inator_app(
        app,
        auth=AuthBundle(empty_router, empty_router, empty_router),
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        static_dir=root,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        data = await client.get("/api/balances")
        missing = await client.get("/api/not-a-route")
        too_large = await client.post(
            "/api/echo",
            content=b"[" + b"1," * (1024 * 1024) + b"1]",
            headers={"Content-Type": "application/json"},
        )
        own_policy = await client.get("/api/public-rates")
        spa = await client.get("/settings")

    assert data.headers["cache-control"] == "no-store"
    assert missing.headers["cache-control"] == "no-store"
    assert too_large.status_code == 413
    assert too_large.headers["cache-control"] == "no-store"
    # A route that chose its own policy keeps it; the SPA is not API.
    assert own_policy.headers["cache-control"] == "public, max-age=60"
    assert "cache-control" not in spa.headers


@pytest.mark.asyncio
async def test_html_served_under_the_api_is_not_stored_either(
    tmp_path: Path,
) -> None:
    # A user's uploaded HTML document comes back through an API route. The
    # delivery hardening's HTML default (revalidate, but keep a copy) is for
    # the SPA shell; under the API prefix the user's data must not be stored.
    root = tmp_path / "static"
    root.mkdir()
    (root / "index.html").write_text("<!doctype html>SPA", encoding="utf-8")

    async def get_db():
        yield None

    app = FastAPI()

    @app.get("/api/documents/1/content")
    async def document_content() -> Response:
        return Response("<!doctype html><p>lab notes</p>", media_type="text/html")

    setup_inator_app(
        app,
        auth=AuthBundle(APIRouter(), APIRouter(), APIRouter()),
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        static_dir=root,
        delivery=DeliveryConfig(),
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        document = await client.get("/api/documents/1/content")
        spa = await client.get("/settings")

    assert document.headers["content-type"].startswith("text/html")
    assert document.headers["cache-control"] == "no-store"
    assert spa.headers["cache-control"] == "no-cache"


@pytest.mark.asyncio
async def test_api_cache_control_can_be_turned_off() -> None:
    async def get_db():
        if False:
            yield None

    app = FastAPI()
    setup_inator_app(
        app,
        auth=AuthBundle(APIRouter(), APIRouter(), APIRouter()),
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        api_cache_control=None,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/health")

    assert "cache-control" not in response.headers


@pytest.mark.asyncio
async def test_a_route_added_after_setup_answers_instead_of_the_spa(tmp_path: Path) -> None:
    root = tmp_path / "static"
    root.mkdir()
    (root / "index.html").write_text("SPA", encoding="utf-8")
    empty_router = APIRouter()
    auth = AuthBundle(empty_router, empty_router, empty_router)

    async def get_db():
        if False:
            yield None

    app = FastAPI()
    setup_inator_app(
        app,
        auth=auth,
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        static_dir=root,
    )

    @app.get("/share/{token}")
    async def share(token: str) -> dict[str, str]:
        return {"shared": token}

    @app.post("/.well-known/hook")
    async def hook() -> dict[str, bool]:
        return {"ok": True}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://app.test"
    ) as http:
        shared = await http.get("/share/abc")
        page = await http.get("/things/12")
        wrong_method = await http.get("/.well-known/hook")

    assert shared.text != "SPA"
    assert shared.json() == {"shared": "abc"}
    # Every other path is still the SPA.
    assert page.status_code == 200 and page.text == "SPA"
    # The later route owns its path: a GET there is its 405, not the SPA.
    assert wrong_method.status_code == 405
