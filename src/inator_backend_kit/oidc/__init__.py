"""Single sign-on with any OpenID Connect provider (Authentik first).

Install with the ``oidc`` extra. The application adds one model and its
migration, ``PasswordLoginFieldsMixin`` on the user, and passes
``oidc=oidc_config_from_env(OidcIdentity)`` to ``create_auth_bundle``; an
admin then fills in the provider at ``/admin/sso``. Until then nothing
changes. ``router`` describes the routes and the lockout guard,
``state`` the attempt cookie, ``provider`` the ID-token checks,
``testing`` a fake provider for tests.
"""

from ..password_login import (
    PASSWORD_LOGIN_DISABLED,
    PasswordLoginFieldsMixin,
    PasswordLoginPolicy,
)
from .models import IntegerUserOidcIdentityMixin, UUIDv7OidcIdentityMixin
from .provider import OidcError, OidcProviderClient
from .router import (
    CLIENT_SECRET_ENV,
    LAST_SIGN_IN_METHOD,
    PASSWORD_LOGIN_LOCKOUT,
    OidcConfig,
    create_oidc_routers,
    oidc_config_from_env,
)
from .settings import ProviderSettings

__all__ = [
    "CLIENT_SECRET_ENV",
    "IntegerUserOidcIdentityMixin",
    "LAST_SIGN_IN_METHOD",
    "OidcConfig",
    "OidcError",
    "OidcProviderClient",
    "PASSWORD_LOGIN_DISABLED",
    "PASSWORD_LOGIN_LOCKOUT",
    "PasswordLoginFieldsMixin",
    "PasswordLoginPolicy",
    "ProviderSettings",
    "UUIDv7OidcIdentityMixin",
    "create_oidc_routers",
    "oidc_config_from_env",
]
