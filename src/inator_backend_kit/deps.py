"""FastAPI dependency factory — creates a `get_current_user` that:
 1. Reads the Bearer token from the Authorization header,
 2. Decodes it via the kit's `decode_token`,
 3. Loads the user from the project's User model and, when the application
    runs browser sessions, requires the token's session to be live.

The factory takes the project's User model + get_db dep + SecurityConfig
so the kit never hard-codes any of those.
"""
from __future__ import annotations

from collections.abc import Awaitable
from datetime import datetime, timezone
from typing import Any, Callable, TypeVar
from weakref import WeakKeyDictionary

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .dependency_error_responses import (
    DependencyErrorResponse,
    declare_dependency_error_responses,
)
from .security import SecurityConfig, decode_token
from .ids import EntityIdParser, InvalidEntityId, entity_id_parser_for_model
from ._account_state import is_account_disabled
from .request_auth import set_request_auth_context

U = TypeVar("U")

_AccessTokenUserLoader = Callable[[str, AsyncSession], Awaitable[Any]]
_BROWSER_SESSION_FIELDS = ("id", "user_id", "expires_at", "revoked_at")
# Access-token dependencies built by the kit, and the browser-session model
# each one checks tokens against (None: stateless). Dependencies an
# application wrote itself are not listed; the kit cannot see what they check.
_ACCESS_TOKEN_DEPENDENCIES: WeakKeyDictionary[Callable[..., Any], type | None] = (
    WeakKeyDictionary()
)
_NOT_BUILT_BY_THE_KIT = object()
ACCESS_TOKEN_REFUSED = DependencyErrorResponse(
    401,
    "The access token is missing, invalid or expired, or its session has ended",
)


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


def _register_access_token_dependency(
    dependency: Callable[..., Any],
    browser_session_model: type | None,
) -> None:
    _ACCESS_TOKEN_DEPENDENCIES[dependency] = browser_session_model


def _require_browser_session_binding(
    dependency: Any,
    browser_session_model: type | None,
    *,
    owner: str,
    remedy: str,
) -> None:
    """Refuse a kit access-token dependency that checks another session model.

    An auth router that runs browser sessions issues only session-bound access
    tokens, so a dependency that ignores the session would keep accepting a
    token after logout or revoke-all. The opposite mismatch would refuse every
    token a stateless router issues. Both fail at startup instead.
    """
    try:
        bound = _ACCESS_TOKEN_DEPENDENCIES.get(dependency, _NOT_BUILT_BY_THE_KIT)
    except TypeError:
        return
    if bound is _NOT_BUILT_BY_THE_KIT or bound is browser_session_model:
        return
    if browser_session_model is None:
        raise ValueError(
            f"{owner} checks access tokens against {bound.__name__}, but no "
            "browser session is configured, so it would refuse every access "
            "token the stateless router issues"
        )
    checked = (
        "does not check access tokens against the browser session"
        if bound is None
        else f"checks access tokens against {bound.__name__}"
    )
    raise ValueError(
        f"{owner} {checked}, but the auth router issues access tokens bound to "
        f"{browser_session_model.__name__} sessions; {remedy}"
    )


def _access_token_user_loader(
    user_model: type,
    config: SecurityConfig,
    *,
    id_parser: EntityIdParser | None = None,
    browser_session_model: type | None = None,
) -> _AccessTokenUserLoader:
    """Return ``load(token, db)``, which resolves an access JWT to its user.

    Every kit dependency that accepts a bearer access token uses this one
    loader, so they all admit exactly the same tokens.

    Without ``browser_session_model`` the token is checked statelessly: the
    legacy JSON token-pair contract, where no session exists. With it, the
    token must name its browser session (``sid``), and that session must
    belong to the token's subject, be unrevoked and be unexpired. The user
    and the session are read together in one statement by primary key, so
    logout, revoke-all, refresh-reuse detection and session expiry end every
    access token issued for the session on its next request. A token without
    ``sid`` is refused: in browser-session mode the kit issues none, and the
    browser gets a bound one from ``/auth/refresh``.
    """
    parse_user_id = entity_id_parser_for_model(user_model, id_parser)
    if browser_session_model is not None:
        missing_fields = [
            name
            for name in _BROWSER_SESSION_FIELDS
            if not hasattr(browser_session_model, name)
        ]
        if missing_fields:
            raise ValueError(
                "Browser session model is missing required fields: "
                + ", ".join(missing_fields)
            )
        parse_session_id = entity_id_parser_for_model(browser_session_model)

    async def load(token: str, db: AsyncSession) -> Any:
        payload = decode_token(config, token)
        if not payload or payload.get("type") != "access":
            raise _unauthorized("Invalid token")
        try:
            user_id = parse_user_id(payload["sub"])
        except (KeyError, InvalidEntityId, ValueError, TypeError):
            raise _unauthorized("Invalid token")

        if browser_session_model is None:
            user = (
                await db.execute(select(user_model).where(user_model.id == user_id))
            ).scalar_one_or_none()
            if not user:
                raise _unauthorized("User not found")
            if is_account_disabled(user):
                raise _unauthorized("Account disabled")
            return user

        if "sid" not in payload:
            raise _unauthorized("Access token is not bound to a browser session")
        try:
            session_id = parse_session_id(payload["sid"])
        except (InvalidEntityId, ValueError, TypeError):
            raise _unauthorized("Invalid token")
        session = browser_session_model
        user = (
            await db.execute(
                select(user_model)
                .join(session, session.user_id == user_model.id)
                .where(
                    user_model.id == user_id,
                    session.id == session_id,
                    session.revoked_at.is_(None),
                    session.expires_at > datetime.now(timezone.utc),
                )
            )
        ).scalar_one_or_none()
        if not user:
            raise _unauthorized("Browser session expired or revoked")
        if is_account_disabled(user):
            raise _unauthorized("Account disabled")
        return user

    return load


def make_get_current_user(
    user_model: type[U],
    get_db: Callable[..., Any],
    config: SecurityConfig,
    *,
    id_parser: EntityIdParser | None = None,
    browser_session_model: type | None = None,
):
    """Build a `get_current_user` FastAPI dependency for a project.

    Applications whose auth router runs browser sessions pass the same
    ``browser_session_model`` as their ``BrowserSessionConfig``; an access
    token is then accepted only while its browser session is live.
    """
    bearer = HTTPBearer(auto_error=False)
    load_user = _access_token_user_loader(
        user_model,
        config,
        id_parser=id_parser,
        browser_session_model=browser_session_model,
    )

    async def get_current_user(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Depends(bearer),
        db: AsyncSession = Depends(get_db),
    ) -> U:
        if not creds:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing token")
        user = await load_user(creds.credentials, db)
        set_request_auth_context(request, kind="jwt", user=user)
        return user

    _register_access_token_dependency(get_current_user, browser_session_model)
    declare_dependency_error_responses(get_current_user, ACCESS_TOKEN_REFUSED)
    return get_current_user
