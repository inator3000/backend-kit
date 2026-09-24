"""FastAPI dependency factory — creates a `get_current_user` that:
 1. Reads the Bearer token from the Authorization header,
 2. Decodes it via the kit's `decode_token`,
 3. Loads the user from the project's User model.

The factory takes the project's User model + get_db dep + SecurityConfig
so the kit never hard-codes any of those.
"""
from __future__ import annotations

from collections.abc import Awaitable
from typing import Any, Callable, TypeVar

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .security import SecurityConfig, decode_token
from .ids import EntityIdParser, InvalidEntityId, entity_id_parser_for_model
from .request_auth import set_request_auth_context

U = TypeVar("U")

_AccessTokenUserLoader = Callable[[str, AsyncSession], Awaitable[Any]]


def _access_token_user_loader(
    user_model: type,
    config: SecurityConfig,
    *,
    id_parser: EntityIdParser | None = None,
) -> _AccessTokenUserLoader:
    """Return ``load(token, db)``, which resolves an access JWT to its user.

    Every kit dependency that accepts a bearer access token uses this one
    loader, so they all admit exactly the same tokens.
    """
    parse_user_id = entity_id_parser_for_model(user_model, id_parser)

    async def load(token: str, db: AsyncSession) -> Any:
        payload = decode_token(config, token)
        if not payload or payload.get("type") != "access":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
        try:
            user_id = parse_user_id(payload["sub"])
        except (KeyError, InvalidEntityId, ValueError, TypeError):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
        user = (
            await db.execute(select(user_model).where(user_model.id == user_id))
        ).scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
        return user

    return load


def make_get_current_user(
    user_model: type[U],
    get_db: Callable[..., Any],
    config: SecurityConfig,
    *,
    id_parser: EntityIdParser | None = None,
):
    """Build a `get_current_user` FastAPI dependency for a project."""
    bearer = HTTPBearer(auto_error=False)
    load_user = _access_token_user_loader(user_model, config, id_parser=id_parser)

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

    return get_current_user
