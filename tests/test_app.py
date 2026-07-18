from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException
import pytest

from inator_backend_kit.app import (
    _static_directory_within,
    _static_file_within,
    setup_inator_app,
)
from inator_backend_kit.wiring import AuthBundle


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
        app_version="test",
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
        app_version="test",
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
        app_version="test",
        auth=auth,
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        static_dir=root,
    )

    assert all(
        getattr(route, "path", None) != "/{full_path:path}"
        for route in app.routes
    )
