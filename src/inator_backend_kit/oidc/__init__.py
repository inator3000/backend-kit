"""Single sign-on with any OpenID Connect provider (Authentik first).

Install with the ``oidc`` extra. The application adds one model and its
migration (the ``oidc_identities`` table) and passes
``oidc=oidc_config_from_env(OidcIdentity)`` to ``create_auth_bundle``.
Everything is configured in the environment (``settings``): nothing changes
until ``OIDC_ISSUER`` and ``OIDC_CLIENT_ID`` are set. ``router`` describes
the routes and the lockout guard, ``state`` the attempt cookie,
``provider`` the ID-token checks, ``usernames`` the names of accounts it
makes, ``testing`` a fake provider for tests.
"""

from ..password_login import (
    BREAK_GLASS_ENV,
    PASSWORD_LOGIN_DISABLED,
    PasswordLoginPolicy,
)
from .models import IntegerUserOidcIdentityMixin, UUIDv7OidcIdentityMixin
from .provider import ASYMMETRIC_ALGORITHMS, OidcError, OidcProviderClient
from .router import (
    LAST_SIGN_IN_METHOD,
    OidcConfig,
    create_oidc_routers,
    oidc_config_from_env,
    password_login_policy_for,
)
from .settings import (
    AUTO_REGISTER_ENV,
    BUTTON_LABEL_ENV,
    CLIENT_ID_ENV,
    CLIENT_SECRET_ENV,
    ENABLED_ENV,
    ISSUER_ENV,
    PASSWORD_LOGIN_ENV,
    ProviderSettings,
    SsoSettings,
    sso_settings_from_env,
)
from .usernames import normalized_username, transliterate, username_candidates

__all__ = [
    "ASYMMETRIC_ALGORITHMS",
    "AUTO_REGISTER_ENV",
    "BREAK_GLASS_ENV",
    "BUTTON_LABEL_ENV",
    "CLIENT_ID_ENV",
    "CLIENT_SECRET_ENV",
    "ENABLED_ENV",
    "ISSUER_ENV",
    "IntegerUserOidcIdentityMixin",
    "LAST_SIGN_IN_METHOD",
    "OidcConfig",
    "OidcError",
    "OidcProviderClient",
    "PASSWORD_LOGIN_DISABLED",
    "PASSWORD_LOGIN_ENV",
    "PasswordLoginPolicy",
    "ProviderSettings",
    "SsoSettings",
    "UUIDv7OidcIdentityMixin",
    "create_oidc_routers",
    "normalized_username",
    "oidc_config_from_env",
    "password_login_policy_for",
    "sso_settings_from_env",
    "transliterate",
    "username_candidates",
]
