"""API-token auth: long-lived bearer credentials for CLIs/integrations.

Token format: ``<prefix><32 url-safe bytes>`` e.g. ``mn_8s2K…``.
Stored as a SHA-256 hash (tokens are long+random — bcrypt is unnecessary
slowdown on a hot path; cf. GitHub PAT design).

A project provides its own ``ApiToken`` SQLAlchemy model and gets:

  POST   /tokens         — create, returns plaintext ONCE
  GET    /tokens         — list (no plaintext)
  DELETE /tokens/{id}    — revoke

Required attrs on ``ApiToken`` (any SQLAlchemy model is fine):
  id, user_id, workspace_id, name, prefix, last4, token_hash,
  created_at, last_used_at, expires_at

Revocation is hard delete — no ``revoked_at`` column needed.
"""
from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, Field, create_model
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .ids import EntityIdParser, InvalidEntityId, entity_id_parser_for_model
from .datetimes import as_utc, is_expired
from .request_auth import set_request_auth_context
from .api_models import ApiTokenCreatedOut, ApiTokenOut, OperationOkOut


_HASH_LEN = 64  # sha256 hex


def hash_token(plaintext: str) -> str:
    """Constant-time-comparable SHA-256 of a token plaintext."""
    return hashlib.sha256(plaintext.encode()).hexdigest()


def generate_token(prefix: str = "inator_") -> str:
    """Return ``<prefix><32 url-safe chars>``."""
    return f"{prefix}{secrets.token_urlsafe(24)}"


_EXPIRY_RE = re.compile(r"^(\d+)([dy])$")


def parse_expires_in(value: str | None) -> Optional[timedelta]:
    """Parse ``7d``/``30d``/``90d``/``1y``/``never``/None → timedelta or None."""
    if value in (None, "", "never"):
        return None
    m = _EXPIRY_RE.match(value)
    if not m:
        raise HTTPException(400, f"Invalid expires_in: {value}")
    n, unit = int(m.group(1)), m.group(2)
    return timedelta(days=n * (365 if unit == "y" else 1))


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


def _token_id_path_schema(token_model: type) -> dict[str, str]:
    """Describe a model ID accurately without changing path validation."""
    try:
        column = token_model.id.property.columns[0]
        python_type = column.type.python_type
    except (AttributeError, IndexError, NotImplementedError, TypeError):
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
            await db.execute(select(T).where(*filters).order_by(T.id.desc()))
        ).scalars().all()
        return [_token_out(t, cfg.out_extra_fn) for t in rows]

    @router.post("", response_model=create_response_model)
    async def create_token(
        payload: _CreateTokenIn,
        user: Any = Depends(cfg.get_current_user),
        workspace: Any = Depends(get_workspace),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        plaintext = generate_token(cfg.prefix)
        ttl = parse_expires_in(payload.expires_in)
        token_kwargs: dict[str, Any] = dict(
            user_id=user.id,
            name=payload.name.strip(),
            prefix=cfg.prefix,
            last4=plaintext[-4:],
            token_hash=hash_token(plaintext),
            expires_at=(datetime.now(timezone.utc) + ttl) if ttl else None,
        )
        if token_is_workspace_scoped:
            token_kwargs["workspace_id"] = workspace.id
        token = T(**token_kwargs)
        db.add(token)
        await db.commit()
        await db.refresh(token)
        return {"plaintext": plaintext, **_token_out(token, cfg.out_extra_fn)}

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
        except (InvalidEntityId, ValueError, TypeError):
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

    return router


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
        row = (await db.execute(
            select(T).where(T.token_hash == hash_token(raw))
        )).scalar_one_or_none()
        if not row:
            raise HTTPException(401, "Invalid API token")
        if is_expired(row.expires_at):
            raise HTTPException(401, "Token expired")

        now = datetime.now(timezone.utc)
        if row.last_used_at is None or (
            now - as_utc(row.last_used_at)
        ).total_seconds() > touch_threshold_seconds:
            row.last_used_at = now
            await db.commit()

        user = (await db.execute(select(U).where(U.id == row.user_id))).scalar_one_or_none()
        if not user:
            raise HTTPException(401, "User not found")
        set_request_auth_context(
            request,
            kind="api_token",
            user=user,
            api_token=row,
        )
        return user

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
):
    """Build a single dependency that accepts EITHER a Bearer JWT OR an
    ``X-API-Token`` header. JWT wins when both are present."""
    from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
    from .security import decode_token

    bearer = HTTPBearer(auto_error=False)
    T, U = token_model, user_model
    parse_user_id = entity_id_parser_for_model(U, user_id_parser)

    async def dep(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Depends(bearer),
        db: AsyncSession = Depends(get_db),
    ) -> Any:
        # 1. JWT
        if creds:
            payload = decode_token(security, creds.credentials)
            if not payload or payload.get("type") != "access":
                raise HTTPException(401, "Invalid token")
            try:
                user_id = parse_user_id(payload["sub"])
            except (KeyError, InvalidEntityId, ValueError, TypeError):
                raise HTTPException(401, "Invalid token")
            user = (await db.execute(select(U).where(U.id == user_id))).scalar_one_or_none()
            if not user:
                raise HTTPException(401, "User not found")
            set_request_auth_context(request, kind="jwt", user=user)
            return user

        # 2. API token
        raw = request.headers.get(header)
        if not raw:
            raise HTTPException(401, "Missing token")
        row = (await db.execute(select(T).where(T.token_hash == hash_token(raw)))).scalar_one_or_none()
        if not row:
            raise HTTPException(401, "Invalid API token")
        if is_expired(row.expires_at):
            raise HTTPException(401, "Token expired")
        now = datetime.now(timezone.utc)
        if row.last_used_at is None or (
            now - as_utc(row.last_used_at)
        ).total_seconds() > touch_threshold_seconds:
            row.last_used_at = now
            await db.commit()
        user = (await db.execute(select(U).where(U.id == row.user_id))).scalar_one_or_none()
        if not user:
            raise HTTPException(401, "User not found")
        set_request_auth_context(
            request,
            kind="api_token",
            user=user,
            api_token=row,
        )
        return user

    return dep
