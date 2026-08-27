from __future__ import annotations

import ast
from pathlib import Path

from inator_backend_kit import auth
from inator_backend_kit import _auth_browser
from inator_backend_kit import _auth_models


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "inator_backend_kit"


def test_auth_facade_preserves_browser_session_symbols() -> None:
    assert auth.BrowserSessionConfig is _auth_browser.BrowserSessionConfig
    assert (
        auth.browser_session_config_from_env
        is _auth_browser.browser_session_config_from_env
    )
    assert auth.cleanup_browser_sessions is _auth_browser.cleanup_browser_sessions


def test_auth_facade_preserves_validation_model_symbols() -> None:
    assert auth._RefreshIn is _auth_models._RefreshIn
    assert auth._LogoutOut is _auth_models._LogoutOut
    assert auth._LoginIn is _auth_models._LoginIn
    assert auth._normalize_username is _auth_models._normalize_username
    assert auth._build_register_schema is _auth_models._build_register_schema
    assert auth._RefreshIn.__module__ == auth.__name__
    assert auth._LogoutOut.__module__ == auth.__name__
    assert auth._LoginIn.__module__ == auth.__name__


def _relative_imports(path: Path) -> dict[str, tuple[str, ...]]:
    imports: dict[str, tuple[str, ...]] = {}
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
            imports[node.module] = tuple(alias.name for alias in node.names)
    return imports


def test_auth_internal_module_and_import_inventory_is_exact() -> None:
    assert {path.name for path in PACKAGE.glob("_auth*.py")} == {
        "_auth_browser.py",
        "_auth_models.py",
        "_auth_session_runtime.py",
    }
    facade_imports = _relative_imports(PACKAGE / "auth.py")
    assert facade_imports["_auth_browser"] == (
        "BrowserSessionConfig",
        "browser_session_config_from_env",
        "cleanup_browser_sessions",
    )
    assert facade_imports["_auth_models"] == (
        "AUTH_PROFILE_FIELD_MAX_LENGTHS",
        "BCRYPT_PASSWORD_MAX_BYTES",
        "INVITE_CODE_MAX_LENGTH",
        "PASSWORD_MIN_LENGTH",
        "REFRESH_TOKEN_MAX_LENGTH",
        "USERNAME_MAX_LENGTH",
        "USERNAME_MIN_LENGTH",
        "USERNAME_PATTERN",
        "_build_register_schema",
        "_LoginIn",
        "_LogoutOut",
        "_normalize_username",
        "_RefreshIn",
    )
    assert facade_imports["_auth_session_runtime"] == ("_BrowserAuthRuntime",)
    runtime_imports = _relative_imports(PACKAGE / "_auth_session_runtime.py")
    assert set(runtime_imports) == {
        "_auth_browser",
        "api_models",
        "ids",
        "security",
    }
    assert "auth" not in runtime_imports


def test_auth_internal_symbol_inventory_is_exact() -> None:
    runtime_tree = ast.parse(
        (PACKAGE / "_auth_session_runtime.py").read_text(encoding="utf-8")
    )
    runtime_class = next(
        node
        for node in runtime_tree.body
        if isinstance(node, ast.ClassDef) and node.name == "_BrowserAuthRuntime"
    )
    assert tuple(
        node.name
        for node in runtime_class.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ) == (
        "cleanup_batch",
        "validate_request",
        "_as_utc",
        "_new_family_expiry",
        "_set_refresh_cookie",
        "clear_refresh_cookie",
        "set_private_response_headers",
        "refresh_rejection",
        "issue_auth_response",
        "_jti_hash",
        "new_session",
        "_decode_refresh_claims",
        "_decode_family_claims",
        "_refresh_claim_expiry",
        "_user_from_refresh_claims",
        "rotate_session",
        "migrate_legacy_refresh",
        "revoke_session",
        "revoke_all_sessions",
    )

    model_tree = ast.parse((PACKAGE / "_auth_models.py").read_text(encoding="utf-8"))
    assert tuple(
        node.name
        for node in model_tree.body
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
    ) == (
        "_RefreshIn",
        "_LogoutOut",
        "_canonicalize_username_input",
        "_validate_password_bytes",
        "_LoginIn",
        "_normalize_username",
        "_build_register_schema",
    )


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


def test_auth_modules_stay_bounded() -> None:
    limits = {
        "auth.py": 790,
        "_auth_browser.py": 340,
        "_auth_models.py": 150,
        "_auth_session_runtime.py": 440,
    }
    for filename, limit in limits.items():
        lines = (PACKAGE / filename).read_text(encoding="utf-8").splitlines()
        assert len(lines) <= limit, f"{filename} has {len(lines)} lines; limit={limit}"
