"""High-level wiring for the common *inator authentication stack."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable

from pydantic import BaseModel, create_model
from sqlalchemy.ext.asyncio import AsyncSession

from .auth import AuthConfig, create_auth_router
from .deps import make_get_current_user
from .invites import InvitesConfig, create_invites_router
from .security import SecurityConfig, security_config_from_env
from .tokens import (
    TokensConfig,
    create_tokens_router,
    make_api_token_auth,
    make_jwt_or_token_auth,
)


@dataclass(frozen=True)
class BackendDependencies:
    security: SecurityConfig
    get_db: Callable[..., Any]
    get_jwt_user: Callable[..., Any]
    get_current_user: Callable[..., Any]
    get_api_token_user: Callable[..., Any]


def create_backend_dependencies(
    *,
    user_model: type,
    token_model: type,
    session_factory: Callable[[], Any],
    security: SecurityConfig | None = None,
) -> BackendDependencies:
    """Build the standard DB and JWT/API-token FastAPI dependencies."""
    resolved_security = security or security_config_from_env()

    async def get_db():
        async with session_factory() as session:
            yield session

    get_jwt_user = make_get_current_user(user_model, get_db, resolved_security)
    get_api_token_user = make_api_token_auth(token_model, user_model, get_db)
    get_current_user = make_jwt_or_token_auth(
        user_model=user_model,
        token_model=token_model,
        get_db=get_db,
        security=resolved_security,
    )
    return BackendDependencies(
        security=resolved_security,
        get_db=get_db,
        get_jwt_user=get_jwt_user,
        get_current_user=get_current_user,
        get_api_token_user=get_api_token_user,
    )


@dataclass(frozen=True)
class AuthBundle:
    auth_router: Any
    tokens_router: Any
    invites_router: Any


def create_auth_bundle(
    *,
    user_model: type,
    invite_model: type,
    token_model: type,
    dependencies: BackendDependencies,
    token_prefix: str,
    profile_fields: Iterable[str] = ("avatar_url", "locale", "email"),
    uppercase_fields: Iterable[str] = ("display_currency",),
) -> AuthBundle:
    """Create auth, API-token and invite routers with standard profile CRUD."""
    fields = tuple(profile_fields)
    uppercase = frozenset(uppercase_fields)
    annotations = {name: (str | None, None) for name in fields}
    UpdateMe = create_model("UpdateMeIn", **annotations)

    def user_out(user: Any) -> dict[str, Any]:
        result = {"id": user.id, "username": user.username}
        for name in fields:
            result[name] = getattr(user, name, None)
        result["is_admin"] = bool(getattr(user, "is_admin", False))
        return result

    def apply_update(user: Any, payload: BaseModel) -> None:
        for name in fields:
            value = getattr(payload, name)
            if value is not None:
                setattr(user, name, value.upper() if name in uppercase else value)

    deps = dependencies
    return AuthBundle(
        auth_router=create_auth_router(
            AuthConfig(
                user_model=user_model,
                get_db=deps.get_db,
                get_current_user=deps.get_jwt_user,
                security=deps.security,
                user_out_fn=user_out,
                update_me_schema=UpdateMe,
                apply_update_fn=apply_update,
                invite_model=invite_model,
            ),
            prefix="/auth",
        ),
        tokens_router=create_tokens_router(
            TokensConfig(
                token_model=token_model,
                get_db=deps.get_db,
                get_current_user=deps.get_jwt_user,
                prefix=token_prefix,
            ),
            prefix="/tokens",
        ),
        invites_router=create_invites_router(
            InvitesConfig(
                invite_model=invite_model,
                user_model=user_model,
                get_db=deps.get_db,
                get_current_user=deps.get_jwt_user,
            )
        ),
    )
