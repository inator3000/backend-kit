"""Single sign-on with any OpenID Connect provider (Authentik first).

Install with the ``oidc`` extra. The application adds one model and its
migration (the ``oidc_identities`` table) and passes
``oidc=oidc_config_from_env(OidcIdentity)`` to ``create_auth_bundle``.
Everything is configured in the environment (``settings``): nothing changes
until ``OIDC_ISSUER`` and ``OIDC_CLIENT_ID`` are set. ``service`` describes
the routes and the lockout guard, ``state`` the attempt cookie,
``provider`` the ID-token checks, ``logout`` signing out at the provider
too, ``pictures`` the provider's picture as
the account avatar, ``usernames`` the names of accounts it makes, ``testing`` a fake provider for tests.

The feature is laid out as the kit's shared feature modules are
(docs/application-architecture.md): ``config`` and ``settings`` (the
environment), ``contracts`` (strict request and response models),
``errors`` (``SsoError`` and its catalog), ``sql`` (repository and unit of
work), ``ports`` (the provider and the session issuer; ``provider`` is the
HTTP adapter), ``service`` (every command and query), and the thin routes
in ``http`` (JSON) and ``redirects`` (the browser's round trip).

Provisional: Thinginator3000 is its first application, with
``@inator/ui-kit``'s single sign-on parts of the same round. Until it runs
on it, the module may change in a minor release.
"""

from ..password_login import (
    BREAK_GLASS_ENV,
    PASSWORD_LOGIN_DISABLED,
    PasswordLoginPolicy,
)
from .models import (
    BrowserSessionOidcMixin,
    IntegerUserOidcIdentityMixin,
    OidcIdentityPictureMixin,
    OidcIdentityRolesMixin,
    UUIDv7OidcIdentityMixin,
)
from .provider import ASYMMETRIC_ALGORITHMS, OidcError, OidcProviderClient
from .config import (
    OidcConfig,
    oidc_config_from_env,
    password_login_policy_for,
    provider_client_for,
)
from .errors import (
    LAST_SIGN_IN_METHOD,
    SSO_ERROR_CATALOG,
    SsoError,
    install_sso_error_handler,
)
from .http import create_oidc_routers
from .logout import ProviderLogout, provider_logout_for
from .ports import OidcProviderPort, SessionIssuer
from .service import OidcFeature, OidcService, Redirect
from .settings import (
    ADMIN_GROUPS_ENV,
    ALLOWED_GROUPS_ENV,
    AUTO_REGISTER_ENV,
    BUTTON_LABEL_ENV,
    CLIENT_ID_ENV,
    CLIENT_SECRET_ENV,
    ENABLED_ENV,
    GROUPS_CLAIM_ENV,
    ISSUER_ENV,
    LOGOUT_AT_PROVIDER_ENV,
    PASSWORD_LOGIN_ENV,
    PICTURE_ALLOW_HTTP_ENV,
    SYNC_EMAIL_ENV,
    SYNC_PICTURE_ENV,
    ProviderSettings,
    SsoSettings,
    sso_settings_from_env,
)
from .usernames import normalized_username, transliterate, username_candidates

__all__ = [
    "ASYMMETRIC_ALGORITHMS",
    "ADMIN_GROUPS_ENV",
    "ALLOWED_GROUPS_ENV",
    "AUTO_REGISTER_ENV",
    "BREAK_GLASS_ENV",
    "BUTTON_LABEL_ENV",
    "BrowserSessionOidcMixin",
    "CLIENT_ID_ENV",
    "CLIENT_SECRET_ENV",
    "ENABLED_ENV",
    "GROUPS_CLAIM_ENV",
    "ISSUER_ENV",
    "IntegerUserOidcIdentityMixin",
    "LAST_SIGN_IN_METHOD",
    "LOGOUT_AT_PROVIDER_ENV",
    "OidcConfig",
    "OidcError",
    "OidcFeature",
    "OidcIdentityPictureMixin",
    "OidcIdentityRolesMixin",
    "OidcProviderClient",
    "OidcProviderPort",
    "OidcService",
    "PASSWORD_LOGIN_DISABLED",
    "PASSWORD_LOGIN_ENV",
    "PICTURE_ALLOW_HTTP_ENV",
    "PasswordLoginPolicy",
    "ProviderLogout",
    "ProviderSettings",
    "Redirect",
    "SSO_ERROR_CATALOG",
    "SYNC_EMAIL_ENV",
    "SYNC_PICTURE_ENV",
    "SessionIssuer",
    "SsoError",
    "SsoSettings",
    "UUIDv7OidcIdentityMixin",
    "create_oidc_routers",
    "install_sso_error_handler",
    "normalized_username",
    "oidc_config_from_env",
    "password_login_policy_for",
    "provider_client_for",
    "provider_logout_for",
    "sso_settings_from_env",
    "transliterate",
    "username_candidates",
]
