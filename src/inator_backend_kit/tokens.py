"""API-token auth: long-lived bearer credentials for CLIs/integrations.

Token format: ``<prefix><32 url-safe bytes>`` e.g. ``mn_8s2K…``.
Stored as a SHA-256 hash (tokens are long+random — bcrypt is unnecessary
slowdown on a hot path; cf. GitHub PAT design).

A project provides its own ``ApiToken`` SQLAlchemy model and gets:

  POST   /tokens         — create, returns plaintext ONCE (with
                           ``require_current_password``, only for the
                           account's current password)
  GET    /tokens         — list (no plaintext)
  DELETE /tokens/{id}    — revoke

Required attrs on ``ApiToken`` (any SQLAlchemy model is fine):
  id, user_id, workspace_id, name, prefix, last4, token_hash,
  created_at, last_used_at, expires_at

Revocation is hard delete — no ``revoked_at`` column needed.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, Field, create_model
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ._auth_models import _LoginPassword
from ._lifetimes import expires_at_after, parse_expires_in
from .ids import EntityIdParser, InvalidEntityId, entity_id_parser_for_model
from .datetimes import as_utc, is_expired
from .dependency_error_responses import (
    DependencyErrorResponse,
    declare_dependency_error_responses,
)
from .deps import _access_token_user_loader, _register_access_token_dependency
from .request_auth import set_request_auth_context
from .api_models import ApiTokenCreatedOut, ApiTokenOut, OperationOkOut
from .auth import CURRENT_PASSWORD_INVALID
from .rate_limit import SlidingWindowRateLimiter
from .security import PasswordWorkLimiter, verify_password


# Stable ``detail.code`` of a ``POST /tokens`` attempt over the login budget
# when it requires the current password. A wrong password answers with the
# code and message of ``POST /auth/password`` (``CURRENT_PASSWORD_INVALID``).
TOKEN_CREATE_RATE_LIMITED = "token_create_rate_limited"

# What the token routes answer when they refuse a request themselves.
_LIFETIME_REFUSED = DependencyErrorResponse(
    400, "expires_in is not a lifetime the server accepts"
)
_CURRENT_PASSWORD_REFUSED = DependencyErrorResponse(
    400, "The current password is incorrect", codes=(CURRENT_PASSWORD_INVALID,)
)
_TOKEN_CREATE_RATE_LIMITED = DependencyErrorResponse(
    429,
    "Too many password attempts from this client; retry after the Retry-After delay",
    codes=(TOKEN_CREATE_RATE_LIMITED,),
    headers={"Retry-After": "Seconds until the next attempt can be accepted"},
)
_ACCOUNT_GONE_MEANWHILE = DependencyErrorResponse(
    401, "The account was deleted during the request"
)
_TOKEN_NOT_FOUND = DependencyErrorResponse(
    404, "The user has no such token in this scope"
)


_HASH_LEN = 64  # sha256 hex


def hash_token(plaintext: str) -> str:
    """Constant-time-comparable SHA-256 of a token plaintext."""
    return hashlib.sha256(plaintext.encode()).hexdigest()


def generate_token(prefix: str = "inator_") -> str:
    """Return ``<prefix><32 url-safe chars>``."""
    return f"{prefix}{secrets.token_urlsafe(24)}"


@dataclass
class TokensConfig:
    """Glue for the tokens router.

    token_model:       SQLAlchemy ApiToken class
    get_db:            FastAPI dep yielding AsyncSession
    get_current_user:  dep returning the User (JWT — not API-token)
    prefix:            token plaintext prefix (e.g. 'mn_' for moneyinator)
    out_extra_fn:      optional (token) → dict — append project-specific fields
                       to the list/create response payload.
    get_current_workspace: JWT-only workspace dependency. Required when the
                       token model exposes workspace_id; create/list/revoke are
                       all scoped to that verified context.
    response_model:    optional replacement for list item responses.
    create_response_model:
                       optional replacement for the create response.
    require_current_password:
                       creating a token needs ``current_password`` in the
                       body, verified with bcrypt: a stolen access token or
                       an unattended signed-in browser cannot turn its
                       minutes into a long-lived credential. A wrong password
                       answers 400 ``current_password_invalid``; every attempt
                       spends one request of ``password_attempt_limiter``
                       (429 ``token_create_rate_limited``).
    password_work_limiter:
                       bcrypt gate, shared with the auth router.
    password_attempt_limiter:
                       the auth router's login limiter, so minting guesses the
                       password no faster than the sign-in form.
    """

    token_model: type
    get_db: Callable[..., Any]
    get_current_user: Callable[..., Any]
    prefix: str = "inator_"
    out_extra_fn: Optional[Callable[[Any], dict]] = None
    token_id_parser: EntityIdParser | None = None
    get_current_workspace: Optional[Callable[..., Any]] = None
    response_model: type[BaseModel] | None = None
    create_response_model: type[BaseModel] | None = None
    require_current_password: bool = False
    password_work_limiter: PasswordWorkLimiter | None = None
    password_attempt_limiter: SlidingWindowRateLimiter | None = None


def _token_out(t: Any, extra: Optional[Callable[[Any], dict]] = None) -> dict:
    status_val = "active"
    if is_expired(t.expires_at):
        status_val = "expired"
    body: dict[str, Any] = {
        "id": str(t.id),
        "name": t.name,
        "prefix": t.prefix,
        "last4": t.last4,
        "created": t.created_at.isoformat() if t.created_at else None,
        "last_used": t.last_used_at.isoformat() if t.last_used_at else None,
        "expires": t.expires_at.isoformat() if t.expires_at else None,
        "status": status_val,
    }
    if hasattr(t, "workspace_id"):
        body["workspace_id"] = str(t.workspace_id)
    if extra:
        body.update(extra(t))
    return body


class _CreateTokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    expires_in: Optional[str] = Field(default="90d", alias="expiresIn")

    model_config = {"populate_by_name": True}


class _CreateTokenWithPasswordIn(_CreateTokenIn):
    # camelCase like ``expiresIn``: the UI kit's panel payload is sent as is.
    current_password: _LoginPassword = Field(alias="currentPassword")


def _token_error(
    status_code: int,
    code: str,
    message: str,
    *,
    headers: dict[str, str] | None = None,
) -> HTTPException:
    return HTTPException(
        status_code, {"code": code, "message": message}, headers=headers
    )


def _token_id_path_schema(token_model: type) -> dict[str, str]:
    """Describe a model ID accurately without changing path validation."""
    try:
        column = token_model.id.property.columns[0]
        python_type = column.type.python_type
    except AttributeError, IndexError, NotImplementedError, TypeError:
        return {}

    if python_type is UUID:
        return {"type": "string", "format": "uuid"}
    if python_type is int:
        return {"type": "integer"}
    return {}


def create_tokens_router(cfg: TokensConfig, *, prefix: str = "/tokens") -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["tokens"])
    T = cfg.token_model
    parse_token_id = entity_id_parser_for_model(T, cfg.token_id_parser)
    token_id_path_schema = _token_id_path_schema(T)
    token_is_workspace_scoped = hasattr(T, "workspace_id")
    if token_is_workspace_scoped and cfg.get_current_workspace is None:
        raise ValueError(
            "TokensConfig.get_current_workspace is required for a token model "
            "with workspace_id"
        )
    default_response_model = (
        create_model(
            "WorkspaceApiTokenOut",
            __base__=ApiTokenOut,
            workspace_id=(UUID, ...),
        )
        if token_is_workspace_scoped
        else ApiTokenOut
    )
    response_model = cfg.response_model or default_response_model
    create_response_model = cfg.create_response_model or (
        create_model(
            "WorkspaceApiTokenCreatedOut",
            __base__=response_model,
            plaintext=(str, ...),
        )
        if token_is_workspace_scoped or cfg.response_model is not None
        else ApiTokenCreatedOut
    )

    async def no_workspace_context() -> None:
        return None

    get_workspace = cfg.get_current_workspace or no_workspace_context
    password_work_limiter = cfg.password_work_limiter or PasswordWorkLimiter()
    if cfg.require_current_password and cfg.password_attempt_limiter is None:
        # Without a budget POST /tokens is an unthrottled password oracle for
        # whoever holds the session; create_auth_bundle passes the login one.
        raise ValueError(
            "TokensConfig.require_current_password needs "
            "password_attempt_limiter (the auth router's login limiter)"
        )

    async def verify_current_password(
        request: Request | None,
        payload: Any,
        user: Any,
        user_id: Any,
        db: AsyncSession,
    ) -> None:
        """Refuse unless ``payload.current_password`` is the user's password.

        Runs as ``POST /auth/password`` does: the attempt is counted first,
        bcrypt runs after the request's read transaction is released, and a
        password replaced meanwhile counts as wrong.
        """

        limiter = cfg.password_attempt_limiter
        if limiter is not None and request is not None:  # None: direct call
            try:
                limiter.check(request)
            except HTTPException as exc:
                raise _token_error(
                    429,
                    TOKEN_CREATE_RATE_LIMITED,
                    "Too many password attempts",
                    headers=exc.headers,
                ) from exc
        verified_hash = user.password_hash
        await db.rollback()
        wrong_password = _token_error(
            400, CURRENT_PASSWORD_INVALID, "The current password is incorrect"
        )
        if not await password_work_limiter.run(
            verify_password, payload.current_password, verified_hash
        ):
            raise wrong_password
        User = type(user)
        current_hash = (
            await db.execute(select(User.password_hash).where(User.id == user_id))
        ).scalar_one_or_none()
        if current_hash is None:
            raise HTTPException(401, "User not found")
        if current_hash != verified_hash:
            raise wrong_password

    @router.get("", response_model=list[response_model])
    async def list_tokens(
        user: Any = Depends(cfg.get_current_user),
        workspace: Any = Depends(get_workspace),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> list[dict]:
        filters = [T.user_id == user.id]
        if token_is_workspace_scoped:
            filters.append(T.workspace_id == workspace.id)
        rows = (
            (await db.execute(select(T).where(*filters).order_by(T.id.desc())))
            .scalars()
            .all()
        )
        return [_token_out(t, cfg.out_extra_fn) for t in rows]

    async def create_token(
        payload: _CreateTokenIn,
        # FastAPI always passes the request; only a direct call has none.
        request: Request = None,  # type: ignore[assignment]
        user: Any = Depends(cfg.get_current_user),
        workspace: Any = Depends(get_workspace),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        # Read before verification releases the transaction and expires them.
        user_id = user.id
        workspace_id = workspace.id if token_is_workspace_scoped else None
        if cfg.require_current_password:
            await verify_current_password(request, payload, user, user_id, db)
        plaintext = generate_token(cfg.prefix)
        ttl = parse_expires_in(payload.expires_in)
        token_kwargs: dict[str, Any] = dict(
            user_id=user_id,
            name=payload.name.strip(),
            prefix=cfg.prefix,
            last4=plaintext[-4:],
            token_hash=hash_token(plaintext),
            expires_at=(
                None if ttl is None else expires_at_after(ttl, payload.expires_in)
            ),
        )
        if token_is_workspace_scoped:
            token_kwargs["workspace_id"] = workspace_id
        token = T(**token_kwargs)
        db.add(token)
        await db.commit()
        await db.refresh(token)
        return {"plaintext": plaintext, **_token_out(token, cfg.out_extra_fn)}

    if cfg.require_current_password:
        create_token.__annotations__["payload"] = _CreateTokenWithPasswordIn
    router.post("", response_model=create_response_model)(create_token)
    declare_dependency_error_responses(
        create_token,
        _LIFETIME_REFUSED,
        *(
            (
                _CURRENT_PASSWORD_REFUSED,
                _TOKEN_CREATE_RATE_LIMITED,
                _ACCOUNT_GONE_MEANWHILE,
            )
            if cfg.require_current_password
            else ()
        ),
    )

    @router.delete("/{token_id}", response_model=OperationOkOut)
    async def revoke_token(
        # Keep the runtime type as str so parse_token_id owns invalid-ID errors.
        token_id: str = Path(json_schema_extra=token_id_path_schema),
        user: Any = Depends(cfg.get_current_user),
        workspace: Any = Depends(get_workspace),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        try:
            parsed_token_id = parse_token_id(token_id)
        except InvalidEntityId, ValueError, TypeError:
            raise HTTPException(404, "Token not found")
        filters = [T.id == parsed_token_id, T.user_id == user.id]
        if token_is_workspace_scoped:
            filters.append(T.workspace_id == workspace.id)
        row = (await db.execute(select(T).where(*filters))).scalar_one_or_none()
        if not row:
            raise HTTPException(404, "Token not found")
        # Hard delete — once revoked there's no audit reason to keep the row
        # around. Anything still holding the plaintext would 401 anyway since
        # the hash is gone. (Invites are different: they're soft-revoked to
        # preserve "this code was issued" history.)
        await db.delete(row)
        await db.commit()
        return {"ok": True}

    declare_dependency_error_responses(revoke_token, _TOKEN_NOT_FOUND)

    return router


API_TOKEN_REFUSED = DependencyErrorResponse(
    401,
    "The API token is missing, unknown, revoked or expired",
)
CREDENTIALS_REFUSED = DependencyErrorResponse(
    401,
    "The access token or API token is missing, invalid, revoked or expired",
)


def make_api_token_auth(
    token_model: type,
    user_model: type,
    get_db: Callable[..., Any],
    *,
    header: str = "X-API-Token",
    touch_threshold_seconds: int = 60,
):
    """Build a FastAPI dependency that resolves ``X-API-Token`` → User.

    Updates ``last_used_at`` at most once per ``touch_threshold_seconds`` to
    avoid hammering the DB with one UPDATE per request.
    """
    T, U = token_model, user_model

    async def dep(
        request: Request,
        db: AsyncSession = Depends(get_db),
    ) -> Any:
        raw = request.headers.get(header)
        if not raw:
            raise HTTPException(401, "Missing API token")
        row = (
            await db.execute(select(T).where(T.token_hash == hash_token(raw)))
        ).scalar_one_or_none()
        if not row:
            raise HTTPException(401, "Invalid API token")
        if is_expired(row.expires_at):
            raise HTTPException(401, "Token expired")

        now = datetime.now(timezone.utc)
        if (
            row.last_used_at is None
            or (now - as_utc(row.last_used_at)).total_seconds()
            > touch_threshold_seconds
        ):
            row.last_used_at = now
            await db.commit()

        user = (
            await db.execute(select(U).where(U.id == row.user_id))
        ).scalar_one_or_none()
        if not user:
            raise HTTPException(401, "User not found")
        set_request_auth_context(
            request,
            kind="api_token",
            user=user,
            api_token=row,
        )
        return user

    declare_dependency_error_responses(dep, API_TOKEN_REFUSED)
    return dep


def make_jwt_or_token_auth(
    user_model: type,
    token_model: type,
    get_db: Callable[..., Any],
    security,  # SecurityConfig (avoid circular import at module level)
    *,
    header: str = "X-API-Token",
    touch_threshold_seconds: int = 60,
    user_id_parser: EntityIdParser | None = None,
    browser_session_model: type | None = None,
):
    """Build a single dependency that accepts EITHER a Bearer JWT OR an
    ``X-API-Token`` header. JWT wins when both are present.

    With ``browser_session_model`` the JWT is accepted only while its browser
    session is live, as in :func:`make_get_current_user`. API tokens are
    opaque, carry no browser session and are unaffected."""
    from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

    bearer = HTTPBearer(auto_error=False)
    T, U = token_model, user_model
    load_jwt_user = _access_token_user_loader(
        U,
        security,
        id_parser=user_id_parser,
        browser_session_model=browser_session_model,
    )

    async def dep(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Depends(bearer),
        db: AsyncSession = Depends(get_db),
    ) -> Any:
        # 1. JWT
        if creds:
            user = await load_jwt_user(creds.credentials, db)
            set_request_auth_context(request, kind="jwt", user=user)
            return user

        # 2. API token
        raw = request.headers.get(header)
        if not raw:
            raise HTTPException(401, "Missing token")
        row = (
            await db.execute(select(T).where(T.token_hash == hash_token(raw)))
        ).scalar_one_or_none()
        if not row:
            raise HTTPException(401, "Invalid API token")
        if is_expired(row.expires_at):
            raise HTTPException(401, "Token expired")
        now = datetime.now(timezone.utc)
        if (
            row.last_used_at is None
            or (now - as_utc(row.last_used_at)).total_seconds()
            > touch_threshold_seconds
        ):
            row.last_used_at = now
            await db.commit()
        user = (
            await db.execute(select(U).where(U.id == row.user_id))
        ).scalar_one_or_none()
        if not user:
            raise HTTPException(401, "User not found")
        set_request_auth_context(
            request,
            kind="api_token",
            user=user,
            api_token=row,
        )
        return user

    _register_access_token_dependency(dep, browser_session_model)
    declare_dependency_error_responses(dep, CREDENTIALS_REFUSED)
    return dep
