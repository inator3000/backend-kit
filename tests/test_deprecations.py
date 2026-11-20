"""K1-P3-2: public API without a consumer warns for one minor before removal.

No application uses ``fastapi_contracts`` or ``workspace_twin_testing``, and
all of them run browser sessions, so the stateless ``POST /auth/refresh``
(refresh tokens neither rotated nor revocable) has no user either. Each
warns with DeprecationWarning since 0.25.0 and goes in 2.0.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import re
import sys
import warnings

import pytest

from inator_backend_kit import (
    AuthConfig,
    BrowserSessionConfig,
    SecurityConfig,
    create_auth_router,
)
from test_password_change import ORIGIN, SECRET, BrowserSession, UpdateMe, User


@pytest.mark.parametrize(
    "module", ["inator_backend_kit.fastapi_contracts", "inator_backend_kit.workspace_twin_testing"]
)
def test_importing_an_unused_module_warns(module, monkeypatch) -> None:
    monkeypatch.delitem(sys.modules, module, raising=False)
    with pytest.warns(DeprecationWarning, match="is deprecated") as caught:
        importlib.import_module(module)

    assert_removal_is_still_ahead(caught[0])


def _release(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split(".")[:3])


def assert_removal_is_still_ahead(warning: warnings.WarningMessage) -> None:
    """The release a warning announces for the removal has not shipped yet:
    one that names a past release tells nobody when to plan for it."""

    announced = re.search(r"removed in (\d+(?:\.\d+)*)", str(warning.message))
    assert announced is not None, str(warning.message)
    installed = _release(importlib.metadata.version("inator-backend-kit"))
    assert _release(announced.group(1)) > installed, str(warning.message)


def _auth_config(**options) -> AuthConfig:
    async def get_db():
        yield None

    async def current_user():
        return None

    return AuthConfig(
        user_model=User,
        get_db=get_db,
        get_current_user=current_user,
        security=SecurityConfig(secret=SECRET),
        user_out_fn=lambda user: {"id": str(user.id)},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda _user, _payload: None,
        **options,
    )


def test_the_stateless_refresh_warns() -> None:
    with pytest.warns(DeprecationWarning, match="stateless POST /auth/refresh") as caught:
        create_auth_router(_auth_config())

    assert_removal_is_still_ahead(caught[0])


def test_browser_sessions_do_not_warn() -> None:
    config = _auth_config(
        browser_session=BrowserSessionConfig(
            cookie_path="/api/auth", public_origin=ORIGIN, session_model=BrowserSession
        )
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        create_auth_router(config)
