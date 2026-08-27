from __future__ import annotations

import ast
from pathlib import Path

from inator_backend_kit import auth
from inator_backend_kit import _auth_browser


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "inator_backend_kit"


def test_auth_facade_preserves_browser_session_symbols() -> None:
    assert auth.BrowserSessionConfig is _auth_browser.BrowserSessionConfig
    assert (
        auth.browser_session_config_from_env
        is _auth_browser.browser_session_config_from_env
    )
    assert auth.cleanup_browser_sessions is _auth_browser.cleanup_browser_sessions


def test_browser_session_engine_stays_transport_free_and_bounded() -> None:
    source = (PACKAGE / "_auth_browser.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".", 1)[0])

    assert "fastapi" not in imported_roots
    assert "starlette" not in imported_roots
    assert len(source.splitlines()) <= 340
    assert len((PACKAGE / "auth.py").read_text(encoding="utf-8").splitlines()) <= 1200
