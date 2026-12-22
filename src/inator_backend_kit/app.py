"""Common FastAPI application bootstrap for the Inator3000 family."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Literal, Sequence
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.routing import Match, Route
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .access_log import AccessLogPolicy, install_private_access_log
from .admin import install_admin_error_handler
from .api_models import StrictResponseModel
from .delivery import DeliveryConfig, install_delivery_hardening
from .dependency_error_responses import install_dependency_error_responses
from .env import env_bool
from .http_errors import (
    DEFAULT_DATABASE_BUSY_RETRY_AFTER_SECONDS,
    cursor_error_handler,
    make_database_busy_handler,
    request_validation_error_handler,
)
from .pagination import CursorError
from .invites import (
    DEFAULT_BOOTSTRAP_INVITE_EXPIRES_IN,
    _configured_bootstrap_expiry,
    _ensure_first_invite,
)
from .readiness import NotReady, ReadinessCheck
from .request_body_limits import RequestBodyLimits, install_request_body_limits
from .request_parameters import require_parameter_metadata_kept
from .version import DEFAULT_VERSION_FILE, get_app_version, make_version_router
from .wiring import AuthBundle

LOGGER = logging.getLogger(__name__)


class HealthResponse(StrictResponseModel):
    """Typed liveness payload shared by every Inator application."""

    ok: Literal[True] = True


def _normalize_cors_origins(origins: Sequence[str]) -> tuple[str, ...]:
    """Validate exact browser origins used by the credentialed API.

    The shared API accepts bearer credentials, so a wildcard is unsafe even
    when cookies are not involved: cross-origin JavaScript could still send an
    ``Authorization`` or ``X-API-Token`` header and read the response.
    """

    if isinstance(origins, str):
        raise TypeError("cors_origins must be a sequence of exact origins")

    normalized: list[str] = []
    seen: set[str] = set()
    for origin in origins:
        if not isinstance(origin, str):
            raise TypeError("CORS origins must be strings")
        if not origin or origin != origin.strip():
            raise ValueError("CORS origins must be non-empty and have no whitespace")
        if origin == "*":
            raise ValueError(
                "Wildcard CORS is unsafe for authenticated APIs; "
                "configure exact origins instead"
            )

        try:
            parsed = urlsplit(origin)
            port = parsed.port
        except ValueError as exc:
            raise ValueError(f"Invalid CORS origin: {origin!r}") from exc
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                f"CORS origin must be an exact http(s) origin without a path: {origin!r}"
            )
        # Reading ``port`` above validates malformed/out-of-range ports.
        del port
        if origin not in seen:
            seen.add(origin)
            normalized.append(origin)
    return tuple(normalized)


def _static_file_within(root: Path, requested_path: str) -> Path | None:
    """Resolve a requested static file without allowing root escape.

    ``Path(root) / requested_path`` is not sufficient for a catch-all route:
    absolute paths, ``..`` segments, and symlinks can otherwise resolve outside
    the bundled SPA directory.  Returning ``None`` lets the caller distinguish
    an unsafe/non-file request from a real static asset.
    """

    if not requested_path:
        return None
    try:
        candidate = (root / requested_path).resolve()
        candidate.relative_to(root)
    except OSError, ValueError:
        return None
    return candidate if candidate.is_file() else None


def _static_directory_within(root: Path, requested_path: str) -> Path | None:
    """Resolve a mounted directory while rejecting symlink escapes."""

    if not requested_path:
        return None
    try:
        candidate = (root / requested_path).resolve()
        candidate.relative_to(root)
    except OSError, ValueError:
        return None
    return candidate if candidate.is_dir() else None


class _ApiCacheControlMiddleware:
    """Give API responses a ``Cache-Control`` unless the route set one."""

    def __init__(self, app: ASGIApp, *, api_prefix: str, value: str) -> None:
        self.app = app
        self.api_prefix = api_prefix.rstrip("/")
        self.value = value

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "") if scope["type"] == "http" else None
        if path is None or not (
            path == self.api_prefix or path.startswith(f"{self.api_prefix}/")
        ):
            await self.app(scope, receive, send)
            return

        async def send_with_cache_control(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).setdefault("Cache-Control", self.value)
            await send(message)

        await self.app(scope, receive, send_with_cache_control)


API_DOCS_ENV = "ENABLE_API_DOCS"
"""Environment switch for the interactive docs pages (Swagger UI, ReDoc).

The OpenAPI document itself stays served: ci-kit's deploy smoke reads it.
"""

# Swagger UI and ReDoc load their scripts and styles from jsDelivr; only the
# docs pages get a policy that allows it.
API_DOCS_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "font-src 'self'; "
    "worker-src 'self' blob:; "
    "img-src 'self' data: https://fastapi.tiangolo.com; "
    "frame-ancestors 'none'"
)

# The docs pages' scripts and stylesheet, pinned to one release each with its
# SHA-384 (Subresource Integrity). FastAPI's own pages load the floating
# ``swagger-ui-dist@5`` and ``redoc@2`` without integrity, so whatever the CDN
# served ran on the application's origin. The hashes are of the files in the
# npm packages, which jsDelivr serves unchanged; a bump updates URL and hash.
API_DOCS_ASSETS: Mapping[str, str] = MappingProxyType(
    {
        "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.33.1/swagger-ui-bundle.js": (
            "sha384-ZPehFMQommnnuaZ4rpxgkgTT2DKFVp4hZC/7pLit+9Lek9T1YGSo23eHFbvNkXkw"
        ),
        "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.33.1/swagger-ui.css": (
            "sha384-Ov4/wv3j2bmct8cDc5X4ngJZohVPzEmc6uDPH8WeljUxO5vtoykvMEfbu9Vh6RaW"
        ),
        "https://cdn.jsdelivr.net/npm/redoc@2.5.4/bundles/redoc.standalone.js": (
            "sha384-w447zOpYfw/1Tv/5AK9NfHTlQIqE3RVR6KY62jCyy9zNDgO64cMwGGP1Fj0zJVf5"
        ),
    }
)
_SWAGGER_UI_JS, _SWAGGER_UI_CSS, _REDOC_JS = API_DOCS_ASSETS


def api_docs_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """``ENABLE_API_DOCS`` (1/0, true/false, yes/no, on/off); on when unset.

    A blank value is off, as the applications that read this variable
    before the kit did treated it.
    """

    source = os.environ if environ is None else environ
    if source.get(API_DOCS_ENV) is not None and not source[API_DOCS_ENV].strip():
        return False
    return env_bool(API_DOCS_ENV, True, environ=environ)


def _docs_pages(app: FastAPI) -> set[str]:
    paths = {app.docs_url, app.redoc_url}
    if app.docs_url:
        paths.add(app.swagger_ui_oauth2_redirect_url)
    return {path for path in paths if path}


def _remove_api_docs(app: FastAPI) -> None:
    paths = _docs_pages(app)
    app.router.routes[:] = [
        route
        for route in app.router.routes
        if getattr(route, "path", None) not in paths
    ]
    app.docs_url = app.redoc_url = None
    app.swagger_ui_oauth2_redirect_url = None


def _with_integrity(html: str) -> str:
    """``html`` with integrity and CORS mode on every pinned asset it loads."""

    for url, integrity in API_DOCS_ASSETS.items():
        for attribute in ("src", "href"):
            html = html.replace(
                f'{attribute}="{url}"',
                f'{attribute}="{url}" integrity="{integrity}" crossorigin="anonymous"',
            )
    return html


def _serve_pinned_api_docs(app: FastAPI) -> None:
    """Replace FastAPI's docs pages with the same pages on the pinned assets."""

    openapi_url = app.openapi_url or ""

    async def swagger_ui_html(request: Request) -> HTMLResponse:
        root_path = request.scope.get("root_path", "").rstrip("/")
        oauth2_redirect_url = app.swagger_ui_oauth2_redirect_url
        page = get_swagger_ui_html(
            openapi_url=root_path + openapi_url,
            title=f"{app.title} - Swagger UI",
            oauth2_redirect_url=root_path + oauth2_redirect_url if oauth2_redirect_url else None,
            init_oauth=app.swagger_ui_init_oauth,
            swagger_ui_parameters=app.swagger_ui_parameters,
            swagger_js_url=_SWAGGER_UI_JS,
            swagger_css_url=_SWAGGER_UI_CSS,
        )
        return HTMLResponse(_with_integrity(bytes(page.body).decode()))

    async def redoc_html(request: Request) -> HTMLResponse:
        root_path = request.scope.get("root_path", "").rstrip("/")
        page = get_redoc_html(
            openapi_url=root_path + openapi_url,
            title=f"{app.title} - ReDoc",
            redoc_js_url=_REDOC_JS,
            # Google Fonts serves CSS that differs per browser: no integrity.
            with_google_fonts=False,
        )
        return HTMLResponse(_with_integrity(bytes(page.body).decode()))

    pages = {app.docs_url: swagger_ui_html, app.redoc_url: redoc_html}
    routes = app.router.routes
    for index, route in enumerate(routes):
        endpoint = pages.get(getattr(route, "path", None)) if isinstance(route, Route) else None
        if endpoint is not None:
            routes[index] = Route(route.path, endpoint, include_in_schema=False)


class _DocsContentSecurityPolicyMiddleware:
    """Give the docs pages the policy that lets Swagger UI and ReDoc load."""

    def __init__(self, app: ASGIApp, *, paths: frozenset[str]) -> None:
        self.app = app
        self.paths = paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") not in self.paths:
            await self.app(scope, receive, send)
            return

        async def send_with_policy(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Content-Security-Policy"] = (
                    API_DOCS_CONTENT_SECURITY_POLICY
                )
            await send(message)

        await self.app(scope, receive, send_with_policy)


def setup_inator_app(
    app: FastAPI,
    *,
    auth: AuthBundle,
    get_db: Callable[..., Any],
    invite_model: type,
    log_prefix: str,
    api_prefix: str = "/api",
    static_dir: str | Path = "/app/static",
    version_file: str | Path = DEFAULT_VERSION_FILE,
    cors_origins: Sequence[str] = (),
    delivery: DeliveryConfig | None = None,
    readiness_checks: Sequence[ReadinessCheck] = (),
    request_body_limits: RequestBodyLimits | None = RequestBodyLimits(),
    api_cache_control: str | None = "no-store",
    api_docs: bool | None = None,
    bootstrap_invite_expires_in: str = DEFAULT_BOOTSTRAP_INVITE_EXPIRES_IN,
    database_busy_retry_after_seconds: int | None = DEFAULT_DATABASE_BUSY_RETRY_AFTER_SECONDS,
    access_log: AccessLogPolicy | None = None,
) -> None:
    """Install shared middleware, system/auth routes, invite seed and SPA.

    An auth bundle built with ``bootstrap=bootstrap_from_env()`` is checked
    at startup instead of seeded: with no user and no ``BOOTSTRAP_CODE`` the
    application refuses to start (``BootstrapCodeRequired``), and with users
    and the code still set it logs one warning, never the value; see
    ``bootstrap``. The admin router of the bundle is mounted too.

    Otherwise, at startup the deprecated :func:`ensure_first_invite` seeds
    the bootstrap invite while
    nobody can get in; it expires after ``bootstrap_invite_expires_in``
    (7 days; "never" keeps it until used). Its code is not logged: the log
    line names ``<the app's interpreter> -m inator_backend_kit.bootstrap_invite``,
    which prints it.

    ``api_docs`` serves the interactive docs pages at the FastAPI app's
    ``docs_url``/``redoc_url``; ``False`` removes them. ``None`` (the
    default) reads ``ENABLE_API_DOCS``, which is on when unset. The OpenAPI
    document at ``openapi_url`` is served either way: ci-kit's deploy smoke
    requires it. The docs pages load Swagger UI and ReDoc from jsDelivr,
    pinned with Subresource Integrity (``API_DOCS_ASSETS``), and get a
    Content-Security-Policy that allows that CDN.

    Every response under ``api_prefix`` carries ``Cache-Control: no-store``
    unless its route set a ``Cache-Control`` of its own: API answers hold a
    user's data, which a shared browser's disk cache or a proxy must not
    keep. ``api_cache_control`` picks another value; ``None`` sets none.

    Every request body is capped before it is parsed: 1 MiB unless a route
    carries ``@request_body_limit(...)``, or ``request_body_limits`` names
    another policy. ``request_body_limits=None`` installs no cap, for an
    application that enforces its own admission before the kit's routes.

    The OpenAPI document lists, per operation, the refusals of the kit
    dependencies the route runs and of the body cap; see
    ``dependency_error_responses``.

    A statement cut off by ``statement_timeout`` (usually a write queued
    behind a lock) or ``lock_timeout``, a deadlock's victim and a
    serialization failure answer 503 ``database_busy`` with ``Retry-After:
    database_busy_retry_after_seconds`` instead of a bare 500; see
    ``make_database_busy_handler``. ``None`` installs no handler.

    ``access_log=AccessLogPolicy()`` keeps uvicorn's line per request but
    without query strings and without the codes some paths carry (invites);
    see ``access_log``. ``None`` leaves uvicorn's lines as they are.
    """
    if access_log is not None:
        install_private_access_log(access_log, api_prefix=api_prefix)
    app.version = get_app_version(version_file)
    app.openapi_schema = None
    # The document also lists what the kit's dependencies and the body cap
    # answer before a handler runs (401, 403, 413, 429 and so on).
    install_dependency_error_responses(app, request_body_limits=request_body_limits)

    # Added first so it sits inside CORS and delivery hardening: its 413/408
    # refusals still get their CORS and security headers.
    if request_body_limits is not None:
        install_request_body_limits(app, request_body_limits)
    allowed_origins = _normalize_cors_origins(cors_origins)
    if allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(allowed_origins),
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    # Outside CORS and the body cap, so the kit's own refusals (413, CORS)
    # are covered too, but inside delivery hardening: its HTML default
    # (``no-cache``, meant for the SPA shell) only fills a header that is
    # still empty, so an HTML answer under the API prefix keeps ``no-store``.
    if api_cache_control is not None:
        app.add_middleware(
            _ApiCacheControlMiddleware,
            api_prefix=api_prefix,
            value=api_cache_control,
        )
    if api_docs is None:
        api_docs = api_docs_enabled()
    if api_docs:
        _serve_pinned_api_docs(app)
        docs_pages = frozenset(_docs_pages(app))
        if docs_pages:
            # Inside delivery hardening, whose policy only fills an empty header.
            app.add_middleware(_DocsContentSecurityPolicyMiddleware, paths=docs_pages)
    else:
        _remove_api_docs(app)
    if delivery is not None:
        install_delivery_hardening(app, delivery)
    app.add_exception_handler(RequestValidationError, request_validation_error_handler)
    app.add_exception_handler(CursorError, cursor_error_handler)
    if database_busy_retry_after_seconds is not None:
        app.add_exception_handler(
            DBAPIError,
            make_database_busy_handler(retry_after_seconds=database_busy_retry_after_seconds),
        )

    @app.get(f"{api_prefix}/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        return HealthResponse()

    # Uptime monitors probe with HEAD. FastAPI routes answer GET only, so the
    # two probe endpoints take HEAD explicitly; it stays out of the schema,
    # where a GET/HEAD pair would share one operationId.
    app.add_api_route(
        f"{api_prefix}/health",
        health,
        methods=["HEAD"],
        response_model=HealthResponse,
        include_in_schema=False,
    )

    @app.api_route(
        f"{api_prefix}/ready", methods=["GET", "HEAD"], include_in_schema=False
    )
    async def readiness(db: AsyncSession = Depends(get_db)):
        current = "the database query"
        try:
            await db.execute(text("SELECT 1"))
            for check in readiness_checks:
                current = getattr(check, "__qualname__", None) or repr(check)
                outcome = await check(db)
                if outcome is False:
                    return JSONResponse(status_code=503, content={"ok": False})
                if isinstance(outcome, NotReady):
                    return JSONResponse(
                        status_code=503,
                        content={"ok": False, "reason": outcome.reason},
                    )
        except Exception:
            # The answer says only "not ready"; the reason goes to the log,
            # or nobody can tell a vanished volume from a missing table.
            LOGGER.exception("%s readiness: %s raised; answered 503", log_prefix, current)
            return JSONResponse(status_code=503, content={"ok": False})
        return {"ok": True}

    app.include_router(
        make_version_router(prefix=f"{api_prefix}/version", version_file=version_file)
    )
    app.include_router(auth.auth_router, prefix=api_prefix)
    app.include_router(auth.tokens_router, prefix=api_prefix)
    app.include_router(auth.invites_router, prefix=api_prefix)
    admin_router = getattr(auth, "admin_router", None)
    if admin_router is not None:
        app.include_router(admin_router, prefix=api_prefix)
        install_admin_error_handler(app)
    # Single sign-on (create_auth_bundle(oidc=...)): /auth/oidc/... and /admin/sso.
    sso_routers = getattr(auth, "sso_routers", ())
    for sso_router in sso_routers:
        app.include_router(sso_router, prefix=api_prefix)
    if sso_routers:
        from .oidc.errors import install_sso_error_handler

        install_sso_error_handler(app)

    _configured_bootstrap_expiry(bootstrap_invite_expires_in)
    bootstrap_check = getattr(auth, "bootstrap_check", None)

    async def seed_first_invite() -> None:
        async for db in get_db():
            if bootstrap_check is not None:
                await bootstrap_check(db, log_prefix)
            else:
                await _ensure_first_invite(
                    db,
                    invite_model,
                    log_prefix=log_prefix,
                    expires_in=bootstrap_invite_expires_in,
                )
            break

    # Starlette does not run ``on_startup`` handlers when an application
    # supplies a custom lifespan. Compose the seed with the router's existing
    # lifespan instead so database/client resources start first and every app
    # keeps the same first-invite contract.
    existing_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan_with_invite_seed(
        application: FastAPI,
    ) -> AsyncIterator[dict[str, Any] | None]:
        # Routes added after setup are checked here, before any request.
        require_parameter_metadata_kept(application)
        async with existing_lifespan(application) as state:
            await seed_first_invite()
            yield state

    app.router.lifespan_context = lifespan_with_invite_seed
    # The routes the application registered before setup fail it at once,
    # in its test suite too, which may never start the lifespan.
    require_parameter_metadata_kept(app)

    root = Path(static_dir).resolve()
    api_route = api_prefix.strip("/")
    if root.is_dir():
        assets = _static_directory_within(root, "assets")
        if assets is not None:
            app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

        index = _static_file_within(root, "index.html")
        if index is None:
            return

        def is_api_path(full_path: str) -> bool:
            return full_path == api_route or full_path.startswith(f"{api_route}/")

        class SpaFallbackRoute(APIRoute):
            """Answers GET and HEAD, and never claims a path under the API or
            one a route registered after it serves.

            A ``HEAD`` catch-all would otherwise fully match ``HEAD
            /api/ready`` and turn the API route's 405 into the fallback's 404.
            A route the application adds after setup (a ``/.well-known/``
            file, a share link) sits behind this one in the router; without
            the second rule it answered in tests, where no static directory
            exists, and served ``index.html`` in the image.
            """

            def matches(self, scope: Scope) -> tuple[Match, Scope]:
                match, child_scope = super().matches(scope)
                if match is Match.NONE:
                    return match, child_scope
                if is_api_path(child_scope["path_params"]["full_path"]):
                    return Match.NONE, {}
                routes = app.router.routes
                later = routes[routes.index(self) + 1 :] if self in routes else []
                if any(route.matches(scope)[0] is not Match.NONE for route in later):
                    return Match.NONE, {}
                return match, child_scope

        async def spa_fallback(full_path: str):
            if is_api_path(full_path):
                raise HTTPException(status_code=404, detail="Not Found")
            candidate = _static_file_within(root, full_path)
            if candidate is not None:
                return FileResponse(str(candidate))
            return FileResponse(str(index))

        # Not an API operation, so it stays out of the served schema; a GET
        # and HEAD pair there would also share one operationId.
        app.router.add_api_route(
            "/{full_path:path}",
            spa_fallback,
            methods=["GET", "HEAD"],
            include_in_schema=False,
            route_class_override=SpaFallbackRoute,
        )
