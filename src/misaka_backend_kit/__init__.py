"""Shared FastAPI building blocks for the *inator3000 family."""
from .security import (
    SecurityConfig,
    security_config_from_env,
    hash_password,
    verify_password,
    make_access_token,
    make_refresh_token,
    decode_token,
)
from .version import VersionInfo, get_git_info, make_version_router
from .deps import make_get_current_user
from .auth import create_auth_router, AuthConfig
from .invites import (
    ensure_first_invite,
    create_invites_router,
    InvitesConfig,
    parse_expires_in as parse_invite_expires_in,
)
from .tokens import (
    TokensConfig,
    create_tokens_router,
    make_api_token_auth,
    make_jwt_or_token_auth,
    hash_token,
    generate_token,
    parse_expires_in,
)
from .models import AuthUserMixin, DisplayCurrencyMixin, InviteCodeMixin, ApiTokenMixin
from .wiring import BackendDependencies, AuthBundle, create_backend_dependencies, create_auth_bundle
from .app import setup_inator_app

__all__ = [
    "SecurityConfig",
    "security_config_from_env",
    "hash_password",
    "verify_password",
    "make_access_token",
    "make_refresh_token",
    "decode_token",
    "VersionInfo",
    "get_git_info",
    "make_version_router",
    "make_get_current_user",
    "create_auth_router",
    "AuthConfig",
    "ensure_first_invite",
    "create_invites_router",
    "InvitesConfig",
    "parse_invite_expires_in",
    "TokensConfig",
    "create_tokens_router",
    "make_api_token_auth",
    "make_jwt_or_token_auth",
    "hash_token",
    "generate_token",
    "parse_expires_in",
    "AuthUserMixin",
    "DisplayCurrencyMixin",
    "InviteCodeMixin",
    "ApiTokenMixin",
    "BackendDependencies",
    "AuthBundle",
    "create_backend_dependencies",
    "create_auth_bundle",
    "setup_inator_app",
]
