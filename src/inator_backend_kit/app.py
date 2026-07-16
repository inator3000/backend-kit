"""Common FastAPI application bootstrap for the Inator3000 family."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Sequence

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .invites import ensure_first_invite
from .version import make_version_router
from .wiring import AuthBundle


def setup_inator_app(
    app: FastAPI,
    *,
    app_version: str,
    auth: AuthBundle,
    get_db: Callable[..., Any],
    invite_model: type,
    log_prefix: str,
    api_prefix: str = "/api",
    static_dir: str | Path = "/app/static",
    cors_origins: Sequence[str] = ("*",),
) -> None:
    """Install shared middleware, system/auth routes, invite seed and SPA."""
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(cors_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get(f"{api_prefix}/health")
    async def health():
        return {"ok": True}

    app.include_router(make_version_router(app_version=app_version, prefix=f"{api_prefix}/version"))
    app.include_router(auth.auth_router, prefix=api_prefix)
    app.include_router(auth.tokens_router, prefix=api_prefix)
    app.include_router(auth.invites_router, prefix=api_prefix)

    @app.on_event("startup")
    async def seed_first_invite() -> None:
        async for db in get_db():
            await ensure_first_invite(db, invite_model, log_prefix=log_prefix)
            break

    root = Path(static_dir)
    if root.is_dir():
        assets = root / "assets"
        if assets.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

        @app.get("/{full_path:path}")
        async def spa_fallback(full_path: str):
            candidate = root / full_path
            if full_path and candidate.is_file():
                return FileResponse(str(candidate))
            return FileResponse(str(root / "index.html"))
