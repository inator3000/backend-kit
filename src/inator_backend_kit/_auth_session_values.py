"""What a browser session records about how it started, without a framework.

Value types shared by the browser-session runtime (the adapter that writes
the session row) and the single sign-on feature's ports and service, which
start sessions through it. Nothing here imports FastAPI or SQLAlchemy: the
transport turns a request into a :class:`SessionClient`
(``_auth_session_runtime.session_client``).
"""

from __future__ import annotations

from dataclasses import dataclass

# How a session signed in (``BrowserSessionSignInMixin.auth_method``).
SIGN_IN_PASSWORD = "password"
SIGN_IN_SSO = "sso"
SIGN_IN_METHODS = frozenset({SIGN_IN_PASSWORD, SIGN_IN_SSO})
SIGN_IN_METHOD_MAX_LENGTH = 16
# The longest single sign-on provider name: the login button label's limit
# (``OIDC_BUTTON_LABEL``) and ``BrowserSessionSignInMixin.auth_provider``'s
# column, so a label the settings accept always fits.
AUTH_PROVIDER_MAX_LENGTH = 64


@dataclass(frozen=True)
class SessionClient:
    """The browser a sign-in or refresh came from."""

    user_agent: str | None
    ip_address: str | None


@dataclass(frozen=True)
class SessionSignIn:
    """How a session signed in: the method and, for single sign-on, the provider's name."""

    method: str
    provider: str | None = None
    # The provider's session (the ID token's ``sid``), recorded where the
    # session model has ``BrowserSessionOidcMixin``.
    oidc_sid: str | None = None


PASSWORD_SIGN_IN = SessionSignIn(SIGN_IN_PASSWORD)
