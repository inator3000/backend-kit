"""Common FastAPI application bootstrap for the Inator3000 family."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Sequence

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .invites import ensure_first_invite
from .version import make_version_router
from .wiring import AuthBundle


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

    @app.get(f"{api_prefix}/ready", include_in_schema=False)
    async def readiness(db: AsyncSession = Depends(get_db)):
        try:
            await db.execute(text("SELECT 1"))
        except SQLAlchemyError:
            return JSONResponse(status_code=503, content={"ok": False})
        return {"ok": True}

    app.include_router(
        make_version_router(app_version=app_version, prefix=f"{api_prefix}/version")
    )
    app.include_router(auth.auth_router, prefix=api_prefix)
    app.include_router(auth.tokens_router, prefix=api_prefix)
    app.include_router(auth.invites_router, prefix=api_prefix)

    async def seed_first_invite() -> None:
        async for db in get_db():
            await ensure_first_invite(db, invite_model, log_prefix=log_prefix)
            break

    app.router.add_event_handler("startup", seed_first_invite)

    root = Path(static_dir).resolve()
    api_route = api_prefix.strip("/")
    if root.is_dir():
        assets = _static_directory_within(root, "assets")
        if assets is not None:
            app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

        index = _static_file_within(root, "index.html")
        if index is None:
            return

        @app.get("/{full_path:path}")
        async def spa_fallback(full_path: str):
            if full_path == api_route or full_path.startswith(f"{api_route}/"):
                raise HTTPException(status_code=404, detail="Not Found")
            candidate = _static_file_within(root, full_path)
            if candidate is not None:
                return FileResponse(str(candidate))
            return FileResponse(str(index))
