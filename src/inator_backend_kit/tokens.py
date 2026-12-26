"""API-token auth: long-lived bearer credentials for CLIs/integrations.

Token format: ``<prefix><32 url-safe bytes>`` e.g. ``mn_8s2K…``.
Stored as a SHA-256 hash (tokens are long+random — bcrypt is unnecessary
slowdown on a hot path; cf. GitHub PAT design).

A project provides its own ``ApiToken`` SQLAlchemy model and gets:

  POST   /tokens         — create, returns plaintext ONCE
  GET    /tokens         — list (no plaintext)
  DELETE /tokens/{id}    — revoke

A workspace-scoped token acts in one workspace. ``POST /tokens`` mints it for
the current workspace, or for the one its ``workspace_id`` names, under the
same membership and role rule as the current one. With
``TokensConfig.every_workspace`` the list and revoke reach the caller's tokens
in every workspace they are still a member of; otherwise only the current
one's.

Required attrs on ``ApiToken`` (any SQLAlchemy model is fine):
  id, user_id, workspace_id, name, prefix, last4, token_hash,
  created_at, last_used_at, expires_at

Revocation is hard delete — no ``revoked_at`` column needed.

Scopes (opt-in): with ``TokensConfig.scopes`` the create route also takes
``scopes``, the token model stores them (``ApiTokenScopesMixin``), and a
route refuses a token whose scopes do not cover it with
:func:`require_api_token_scope`. A token without scopes reaches everything
(``all``), so tokens minted before an application adopted scopes keep
working.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Annotated, Any, Callable, Iterable, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Request
from pydantic import BaseModel, Field, create_model, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ._lifetimes import expires_at_after, parse_expires_in
from ._account_state import is_account_disabled
from .ids import EntityIdParser, InvalidEntityId, entity_id_parser_for_model
from .audit import INCLUDE_ALL_WORKSPACES_OPTION
from .datetimes import as_utc, is_expired
from .dependency_error_responses import (
    DependencyErrorResponse,
    declare_dependency_error_responses,
)
from .deps import _access_token_user_loader, _register_access_token_dependency
from .request_auth import get_request_auth_context, set_request_auth_context
from .api_models import ApiTokenCreatedOut, ApiTokenOut, OperationOkOut, TokenWhoamiOut
from .validation import bounded_string
from .workspaces import workspace_resolution
from .rate_limit import SlidingWindowRateLimiter
from .security import PasswordWorkLimiter


# ``detail.code`` of the 429 ``POST /tokens`` gave while minting needed the
# current password. Nothing answers it since 1.12.0; kept so an import of it
# still works. Removed in 3.0.
TOKEN_CREATE_RATE_LIMITED = "token_create_rate_limited"

# What the token routes answer when they refuse a request themselves.
_LIFETIME_REFUSED = DependencyErrorResponse(
    400, "expires_in is not a lifetime the server accepts"
)
_TOKEN_NOT_FOUND = DependencyErrorResponse(
    404, "The user has no such token in this scope"
)


_HASH_LEN = 64  # sha256 hex
_DEFAULT_TOKEN_EXPIRES_IN = "90d"

# The scope every token has unless it was minted with a narrower one.
API_TOKEN_SCOPE_ALL = "all"
# Stable ``detail.code`` of a 403 for a token whose scopes miss the route.
API_TOKEN_SCOPE_INSUFFICIENT = "api_token_scope_insufficient"
_SCOPES_COLUMN_LENGTH = 255  # ApiTokenScopesMixin.scopes
API_TOKEN_SCOPE_REFUSED = DependencyErrorResponse(
    403,
    "The API token's scopes do not cover this operation",
    codes=(API_TOKEN_SCOPE_INSUFFICIENT,),
)


def _by_hash(token_model: Any, raw: str) -> Any:
    # A token names its account, whatever workspace it was minted for: the
    # lookup runs before any workspace is known (a fail-closed statement
    # scope refused it, a 500) or in a session bound to another one (a
    # token of workspace B was "invalid" there).
    return (
        select(token_model)
        .where(token_model.token_hash == hash_token(raw))
        .execution_options(**{INCLUDE_ALL_WORKSPACES_OPTION: True})
    )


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
                       all scoped to that verified context. When the kit built
                       it all the way down (``make_get_current_workspace``,
                       optionally wrapped in ``make_require_workspace_roles``;
                       not a role gate over a hand-written dependency),
                       ``POST /tokens``
                       also takes ``workspace_id``: the workspace the token
                       acts in, which the caller must be a member of with a
                       role the dependency accepts (a non-member gets the
                       dependency's 404 ``workspace_not_found``, a role it
                       refuses its 403). Without it the token acts in the
                       current workspace.
    every_workspace:   ``GET /tokens`` lists, and ``DELETE /tokens/{id}``
                       revokes, the caller's tokens in every workspace they
                       are still a member of, each item naming its
                       ``workspace_id``; neither needs ``X-Workspace-ID``.
                       Membership only: the role rule of
                       ``get_current_workspace`` is not applied to them, so a
                       viewer still sees and revokes a token they minted as
                       an editor. Needs a workspace-scoped token model and a
                       ``get_current_workspace`` the kit built all the way
                       down (it names the membership model).
    response_model:    optional replacement for list item responses.
    create_response_model:
                       optional replacement for the create response.
    require_current_password, password_work_limiter, password_attempt_limiter:
                       ignored since 1.12.0 and removed in 3.0. Creating a
                       token no longer asks for the current password (an
                       account signed in through OIDC has none); a
                       ``currentPassword`` an older client still sends is
                       ignored.
    get_token_user:    dep accepting a Bearer JWT or an ``X-API-Token`` (the
                       backend's ``get_current_user``). With it the router adds
                       ``GET /tokens/whoami``: who the credential is and, for an
                       API token, its name, expiry and workspace, the request a
                       new token's quick start shows, answered by the token
                       alone.
    scopes:            narrower scopes a token may be minted with besides
                       ``all`` (e.g. ``("measurements",)``). Non-empty means
                       ``POST /tokens`` takes ``scopes`` (default ``["all"]``),
                       the token model needs a ``scopes`` column
                       (``ApiTokenScopesMixin``) and token responses carry
                       ``scopes``. Routes enforce them with
                       :func:`require_api_token_scope`.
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
    scopes: tuple[str, ...] = ()
    get_token_user: Optional[Callable[..., Any]] = None
    every_workspace: bool = False


def api_token_scopes(token: Any) -> frozenset[str]:
    """The scopes an API token row was minted with; none stored means all."""
    stored = getattr(token, "scopes", None)
    names = frozenset(stored.split()) if stored else frozenset()
    return names or frozenset({API_TOKEN_SCOPE_ALL})


def require_api_token_scope(request: Request, *accepted: str) -> None:
    """Refuse an API-token request whose token covers none of ``accepted``.

    Call it from a dependency that depends on authentication, so the auth
    dependency has run first. ``all`` is always accepted; JWT (browser)
    requests pass untouched, since scopes narrow only API tokens. Raises 403
    ``api_token_scope_insufficient``; declare :data:`API_TOKEN_SCOPE_REFUSED`
    on the dependency so the OpenAPI document lists it.

    A request nobody authenticated yet raises ``RuntimeError``: a guard
    ordered before authentication would otherwise let every token through.
    """
    context = get_request_auth_context(request)
    if context is None:
        raise RuntimeError(
            "require_api_token_scope ran before authentication; call it from a "
            "dependency that depends on the auth dependency"
        )
    if context.kind != "api_token":
        return
    scopes = api_token_scopes(context.api_token)
    if API_TOKEN_SCOPE_ALL in scopes or scopes.intersection(accepted):
        return
    raise _token_error(
        403,
        API_TOKEN_SCOPE_INSUFFICIENT,
        "This API token's scopes do not cover this operation",
    )


def _offered_scopes(scopes: Iterable[str]) -> tuple[str, ...]:
    offered = tuple(dict.fromkeys(scopes))
    for name in offered:
        if not name or name != name.strip() or len(name.split()) != 1:
            raise ValueError(f"TokensConfig.scopes: {name!r} is not a scope name")
    if API_TOKEN_SCOPE_ALL in offered:
        raise ValueError(
            f"TokensConfig.scopes lists the narrower scopes; "
            f"{API_TOKEN_SCOPE_ALL!r} is always offered"
        )
    if len(" ".join(offered)) > _SCOPES_COLUMN_LENGTH:
        raise ValueError(
            "TokensConfig.scopes: all names together must fit the "
            f"{_SCOPES_COLUMN_LENGTH}-character scopes column"
        )
    return offered


def _stored_scopes(requested: Iterable[str]) -> str:
    names = set(requested)
    if not names or API_TOKEN_SCOPE_ALL in names:
        return API_TOKEN_SCOPE_ALL
    return " ".join(sorted(names))


def _token_out(
    t: Any,
    extra: Optional[Callable[[Any], dict]] = None,
    *,
    with_scopes: bool = False,
) -> dict:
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
    if with_scopes:
        body["scopes"] = sorted(api_token_scopes(t))
    if extra:
        body.update(extra(t))
    return body


class _CreateTokenIn(BaseModel):
    name: Annotated[
        str,
        bounded_string(
            min_length=1, max_length=128, strip_whitespace=True, single_line=True
        ),
    ]
    # Only "never" means never: an empty or null lifetime (a select left unset)
    # is the default, as it is for an invite.
    expires_in: Optional[str] = Field(
        default=_DEFAULT_TOKEN_EXPIRES_IN, alias="expiresIn"
    )

    model_config = {"populate_by_name": True}

    @field_validator("expires_in", mode="before")
    @classmethod
    def _empty_lifetime_is_the_default(cls, value: Any) -> Any:
        return _DEFAULT_TOKEN_EXPIRES_IN if value in (None, "") else value

    @model_validator(mode="before")
    @classmethod
    def _no_scopes_where_there_are_none(cls, value: Any) -> Any:
        # Ignored, a request for a read-only token was answered with one that
        # writes. Other unknown fields stay ignored: older pages send some.
        if (
            "scopes" not in cls.model_fields
            and isinstance(value, dict)
            and value.get("scopes") is not None
        ):
            raise ValueError(
                "This application's tokens have no scopes: leave scopes out, "
                "the token can do what its owner can"
            )
        return value


@dataclass(frozen=True)
class _WorkspaceHeader:
    request: Request
    value: str | None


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
    offered_scopes = _offered_scopes(cfg.scopes)
    with_scopes = bool(offered_scopes)
    if with_scopes and not hasattr(T, "scopes"):
        raise ValueError(
            "TokensConfig.scopes needs a token model with a scopes column "
            "(ApiTokenScopesMixin)"
        )
    if token_is_workspace_scoped and cfg.get_current_workspace is None:
        raise ValueError(
            "TokensConfig.get_current_workspace is required for a token model "
            "with workspace_id"
        )
    resolution = (
        workspace_resolution(cfg.get_current_workspace)
        if token_is_workspace_scoped
        else None
    )
    if cfg.every_workspace and resolution is None:
        raise ValueError(
            "TokensConfig.every_workspace needs a token model with workspace_id "
            "and a get_current_workspace whose innermost dependency is "
            "make_get_current_workspace's (make_require_workspace_roles over a "
            "hand-written dependency has no workspace_resolution)"
        )
    scope_names = (API_TOKEN_SCOPE_ALL, *offered_scopes)
    ScopeName = Literal[scope_names]  # type: ignore[valid-type]
    out_fields: dict[str, Any] = {}
    if token_is_workspace_scoped:
        out_fields["workspace_id"] = (UUID, ...)
    if with_scopes:
        # Plain strings: a row minted under a name the application has since
        # dropped must still list (and be revocable), not fail validation.
        out_fields["scopes"] = (list[str], ...)
    default_response_model = (
        create_model(
            "WorkspaceApiTokenOut"
            if token_is_workspace_scoped
            else "ScopedApiTokenOut",
            __base__=ApiTokenOut,
            **out_fields,
        )
        if out_fields
        else ApiTokenOut
    )
    response_model = cfg.response_model or default_response_model
    create_response_model = cfg.create_response_model or (
        create_model(
            "WorkspaceApiTokenCreatedOut"
            if token_is_workspace_scoped
            else "ScopedApiTokenCreatedOut",
            __base__=response_model,
            plaintext=(str, ...),
        )
        if out_fields or cfg.response_model is not None
        else ApiTokenCreatedOut
    )
    create_input_model: type[BaseModel] = _CreateTokenIn
    if resolution is not None:
        # The same schema name as before the field: an application's
        # generated client keeps its type, which only gains workspaceId.
        create_input_model = create_model(
            "_CreateTokenIn",
            __base__=create_input_model,
            workspace_id=(
                Optional[UUID],
                Field(default=None, alias="workspaceId"),
            ),
        )
    if with_scopes:
        create_input_model = create_model(
            "CreateScopedTokenIn",
            __base__=create_input_model,
            scopes=(
                list[ScopeName],
                Field(
                    default_factory=lambda: [API_TOKEN_SCOPE_ALL],
                    min_length=1,
                    max_length=len(scope_names),
                ),
            ),
        )

    async def no_workspace_context() -> None:
        return None

    get_workspace = cfg.get_current_workspace or no_workspace_context
    # The workspace POST /tokens mints for: the dependency's own verdict
    # when it cannot be resolved again for a body's workspace_id, otherwise
    # just the header, resolved with the body in hand.
    create_workspace: Callable[..., Any] = get_workspace
    if resolution is not None:
        header_name = resolution.config.header

        async def selected_workspace_header(
            request: Request,
            workspace_header: str | None = Header(default=None, alias=header_name),
        ) -> _WorkspaceHeader:
            return _WorkspaceHeader(request, workspace_header)

        declare_dependency_error_responses(
            selected_workspace_header, *resolution.refusals
        )
        create_workspace = selected_workspace_header

    def member_tokens(*criteria: Any) -> Any:
        # The caller's tokens in the workspaces they still belong to, past
        # any statement scope: the request names no workspace.
        M = resolution.config.membership_model  # type: ignore[union-attr]
        return (
            select(T)
            .join(M, (M.workspace_id == T.workspace_id) & (M.user_id == T.user_id))
            .where(*criteria)
            .execution_options(**{INCLUDE_ALL_WORKSPACES_OPTION: True})
        )

    if cfg.get_token_user is not None:

        @router.get("/whoami", response_model=TokenWhoamiOut)
        async def whoami(
            request: Request,
            user: Any = Depends(cfg.get_token_user),
        ) -> dict:
            context = get_request_auth_context(request)
            token = context.api_token if context is not None else None
            workspace_id = (
                getattr(token, "workspace_id", None) if token is not None else None
            )
            return {
                "username": str(getattr(user, "username", "")),
                "via": "api_token" if token is not None else "jwt",
                "token_name": getattr(token, "name", None)
                if token is not None
                else None,
                "token_expires_at": getattr(token, "expires_at", None)
                if token is not None
                else None,
                "workspace_id": str(workspace_id) if workspace_id is not None else None,
            }

    list_workspace = no_workspace_context if cfg.every_workspace else get_workspace

    @router.get("", response_model=list[response_model])
    async def list_tokens(
        user: Any = Depends(cfg.get_current_user),
        workspace: Any = Depends(list_workspace),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> list[dict]:
        if cfg.every_workspace:
            query = member_tokens(T.user_id == user.id)
        else:
            filters = [T.user_id == user.id]
            if token_is_workspace_scoped:
                filters.append(T.workspace_id == workspace.id)
            query = select(T).where(*filters)
        rows = (await db.execute(query.order_by(T.id.desc()))).scalars().all()
        return [_token_out(t, cfg.out_extra_fn, with_scopes=with_scopes) for t in rows]

    async def create_token(
        payload: _CreateTokenIn,
        user: Any = Depends(cfg.get_current_user),
        workspace: Any = Depends(create_workspace),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        if resolution is not None:
            chosen = getattr(payload, "workspace_id", None)
            workspace = await resolution.resolve(
                workspace.request,
                user,
                db,
                str(chosen) if chosen is not None else workspace.value,
            )
        user_id = user.id
        workspace_id = workspace.id if token_is_workspace_scoped else None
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
        if with_scopes:
            token_kwargs["scopes"] = _stored_scopes(payload.scopes)
        token = T(**token_kwargs)
        db.add(token)
        await db.commit()
        await db.refresh(token)
        return {
            "plaintext": plaintext,
            **_token_out(token, cfg.out_extra_fn, with_scopes=with_scopes),
        }

    create_token.__annotations__["payload"] = create_input_model
    router.post("", response_model=create_response_model)(create_token)
    declare_dependency_error_responses(create_token, _LIFETIME_REFUSED)

    @router.delete("/{token_id}", response_model=OperationOkOut)
    async def revoke_token(
        # Keep the runtime type as str so parse_token_id owns invalid-ID errors.
        token_id: str = Path(json_schema_extra=token_id_path_schema),
        user: Any = Depends(cfg.get_current_user),
        workspace: Any = Depends(list_workspace),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        try:
            parsed_token_id = parse_token_id(token_id)
        except InvalidEntityId, ValueError, TypeError:
            raise HTTPException(404, "Token not found")
        filters = [T.id == parsed_token_id, T.user_id == user.id]
        if cfg.every_workspace:
            query = member_tokens(*filters)
        else:
            if token_is_workspace_scoped:
                filters.append(T.workspace_id == workspace.id)
            query = select(T).where(*filters)
        row = (await db.execute(query)).scalar_one_or_none()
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
        row = (await db.execute(_by_hash(T, raw))).scalar_one_or_none()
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
        if is_account_disabled(user):
            raise HTTPException(401, "Account disabled")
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
        row = (await db.execute(_by_hash(T, raw))).scalar_one_or_none()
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
        if is_account_disabled(user):
            raise HTTPException(401, "Account disabled")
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
