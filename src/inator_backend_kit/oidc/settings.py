"""Single sign-on settings, read from the environment only.

- ``OIDC_ISSUER``: the provider's issuer URL, exactly as its discovery
  document names it (Authentik: the provider's "OpenID Configuration
  Issuer", trailing slash included).
- ``OIDC_CLIENT_ID``: the application's client id at the provider.
- ``OIDC_CLIENT_SECRET``: the confidential client's secret. Unset makes a
  public client that proves itself by PKCE alone. No route returns it.
- ``OIDC_BUTTON_LABEL``: the provider's name on the login button, "Sign in
  with <label>" (default ``SSO``), and in the login page's notices.
- ``OIDC_ENABLED``: single sign-on is on once the issuer and client id are
  set; ``off`` switches it off without removing them.
- ``OIDC_AUTO_REGISTER``: ``on`` creates an account on the first sign-in of
  an identity nobody linked yet; off by default.
- ``PASSWORD_LOGIN``: ``off`` switches password sign-in off for the whole
  instance. The lockout guard keeps it on until single sign-on is enabled
  and an admin has linked their own account (``password_login``).
- ``OIDC_SYNC_PICTURE``: ``off`` stops storing the provider's ``picture``
  as the account avatar at sign-in (``pictures``); on by default.
- ``OIDC_SYNC_EMAIL``: ``on`` makes each single sign-on copy the provider's
  verified email (``email_verified`` true) to the account, unless another
  account already has that address; off by default.
- ``OIDC_GROUPS_CLAIM``: the ID token claim that lists the account's groups
  at the provider (default ``groups``, which Authentik sends with the
  ``profile`` scope). Always checked: a value that is not a claim name
  stops startup even while the two below are unset.
- ``OIDC_ADMIN_GROUPS``: comma-separated group names. Set, at each single
  sign-on the admin role mirrors them exactly (a member is an admin, a
  non-member is not); a token without the groups claim changes nothing.
  Unset: admins are not managed by single sign-on.
- ``OIDC_ALLOWED_GROUPS``: comma-separated group names. Set, a single
  sign-on of an account in none of them is refused with
  ``sso_error=not_allowed``, one whose token has no groups claim with
  ``sso_error=groups_missing``. Unset: anyone the provider lets through.
- ``OIDC_LOGOUT_AT_PROVIDER``: on by default: signing out of a session that
  single sign-on started also sends the browser to the provider's
  ``end_session_endpoint`` (``logout``), so the provider can end its own
  session too; ``off`` signs out of the application only.
- ``OIDC_PICTURE_ALLOW_HTTP``: ``on`` fetches ``http://`` pictures too, for
  a local provider in development; off by default.
- ``OIDC_PICTURE_ALLOWED_NETWORKS``, ``OIDC_PICTURE_BLOCKED_NETWORKS``,
  ``OIDC_PICTURE_NAT64_NETWORKS``: where a picture may be fetched from
  besides public addresses (``outbound_policy_from_env``), e.g. the LAN a
  self-hosted provider lives in.

Switches take ``on``/``off`` (also ``1``/``0``, ``true``/``false``,
``yes``/``no``). A value that cannot be read, or an issuer without a client
id, stops the application at startup with the variable's name.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from .._auth_session_values import AUTH_PROVIDER_MAX_LENGTH

ISSUER_ENV = "OIDC_ISSUER"
CLIENT_ID_ENV = "OIDC_CLIENT_ID"
CLIENT_SECRET_ENV = "OIDC_CLIENT_SECRET"
BUTTON_LABEL_ENV = "OIDC_BUTTON_LABEL"
ENABLED_ENV = "OIDC_ENABLED"
AUTO_REGISTER_ENV = "OIDC_AUTO_REGISTER"
PASSWORD_LOGIN_ENV = "PASSWORD_LOGIN"
SYNC_PICTURE_ENV = "OIDC_SYNC_PICTURE"
PICTURE_ALLOW_HTTP_ENV = "OIDC_PICTURE_ALLOW_HTTP"
LOGOUT_AT_PROVIDER_ENV = "OIDC_LOGOUT_AT_PROVIDER"
SYNC_EMAIL_ENV = "OIDC_SYNC_EMAIL"
GROUPS_CLAIM_ENV = "OIDC_GROUPS_CLAIM"
ADMIN_GROUPS_ENV = "OIDC_ADMIN_GROUPS"
ALLOWED_GROUPS_ENV = "OIDC_ALLOWED_GROUPS"
DEFAULT_GROUPS_CLAIM = "groups"
GROUP_NAME_MAX_LENGTH = 255
PICTURE_POLICY_PREFIX = "OIDC_PICTURE"

DEFAULT_SLUG = "sso"
# A provider's slug names its routes (``/auth/oidc/<slug>/…``), the state
# cookie's path and ``oidc_identities.provider`` (32 characters): lowercase
# letters, digits, ``-`` and ``_``. The routes refuse any other slug by name
# (422) before it reaches a cookie or the database.
SLUG_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,31}$"
DEFAULT_LABEL = "SSO"
LABEL_MAX_LENGTH = AUTH_PROVIDER_MAX_LENGTH
ISSUER_MAX_LENGTH = 512
CLIENT_ID_MAX_LENGTH = 255

_ON = ("1", "on", "true", "yes")
_OFF = ("0", "off", "false", "no")


@dataclass(frozen=True)
class ProviderSettings:
    slug: str
    label: str
    issuer: str
    client_id: str
    enabled: bool = True

    def __post_init__(self) -> None:
        # The routes refuse any other slug (422), so a provider named one
        # could never be signed in with: refuse it where it is made.
        if not isinstance(self.slug, str) or not re.fullmatch(SLUG_PATTERN, self.slug):
            raise ValueError(
                f"slug={self.slug!r} must be 1 to 32 lowercase letters, digits, '-' or '_', "
                "starting with a letter or a digit"
            )


@dataclass(frozen=True)
class SsoSettings:
    """Everything single sign-on reads from the environment."""

    provider: ProviderSettings | None = None
    client_secret: str | None = None
    registration: bool = False
    password_login: bool = True
    sync_picture: bool = True
    picture_allow_http: bool = False
    logout_at_provider: bool = True
    sync_email: bool = False
    groups_claim: str = DEFAULT_GROUPS_CLAIM
    admin_groups: frozenset[str] | None = None
    allowed_groups: frozenset[str] | None = None


def group_names(environ: Mapping[str, str], name: str) -> frozenset[str] | None:
    """A comma-separated list of group names; None when unset or empty."""

    value = environ.get(name, "").strip()
    if not value:
        return None
    names = frozenset(part.strip() for part in value.split(",") if part.strip())
    if not names:
        return None
    too_long = [n for n in names if len(n) > GROUP_NAME_MAX_LENGTH]
    if too_long:
        raise ValueError(f"{name}: a group name takes at most {GROUP_NAME_MAX_LENGTH} characters")
    return names


def issuer_problem(issuer: str, *, allow_insecure_issuer: bool = False) -> str | None:
    """Why ``issuer`` cannot be used, in words; None if fine."""

    if len(issuer) > ISSUER_MAX_LENGTH:
        return f"the issuer URL takes at most {ISSUER_MAX_LENGTH} characters"
    parts = urlsplit(issuer)
    schemes = ("https", "http") if allow_insecure_issuer else ("https",)
    if parts.scheme not in schemes or not parts.hostname:
        return "the issuer URL must be an https:// URL"
    if parts.query or parts.fragment or parts.username or parts.password:
        return "the issuer URL takes no query, fragment or credentials"
    return None


def _switch(environ: Mapping[str, str], name: str, default: bool) -> bool:
    value = environ.get(name, "").strip().lower()
    if not value:
        return default
    if value in _ON:
        return True
    if value in _OFF:
        return False
    raise ValueError(f"{name} must be on or off, not {value!r}")


def sso_settings_from_env(
    environ: Mapping[str, str] | None = None,
    *,
    slug: str = DEFAULT_SLUG,
    allow_insecure_issuer: bool = False,
) -> SsoSettings:
    env = os.environ if environ is None else environ
    issuer = env.get(ISSUER_ENV, "").strip()
    client_id = env.get(CLIENT_ID_ENV, "").strip()
    label = env.get(BUTTON_LABEL_ENV, "").strip() or DEFAULT_LABEL
    if issuer and not client_id:
        raise ValueError(f"{ISSUER_ENV} is set but {CLIENT_ID_ENV} is not")
    if client_id and not issuer:
        raise ValueError(f"{CLIENT_ID_ENV} is set but {ISSUER_ENV} is not")
    provider = None
    if issuer:
        problem = issuer_problem(issuer, allow_insecure_issuer=allow_insecure_issuer)
        if problem is not None:
            raise ValueError(f"{ISSUER_ENV}: {problem}")
        if len(client_id) > CLIENT_ID_MAX_LENGTH:
            raise ValueError(f"{CLIENT_ID_ENV} takes at most {CLIENT_ID_MAX_LENGTH} characters")
        if len(label) > LABEL_MAX_LENGTH:
            raise ValueError(f"{BUTTON_LABEL_ENV} takes at most {LABEL_MAX_LENGTH} characters")
        provider = ProviderSettings(
            slug=slug,
            label=label,
            issuer=issuer,
            client_id=client_id,
            enabled=_switch(env, ENABLED_ENV, True),
        )
    return SsoSettings(
        provider=provider,
        client_secret=env.get(CLIENT_SECRET_ENV, "").strip() or None,
        registration=_switch(env, AUTO_REGISTER_ENV, False),
        password_login=_switch(env, PASSWORD_LOGIN_ENV, True),
        sync_picture=_switch(env, SYNC_PICTURE_ENV, True),
        picture_allow_http=_switch(env, PICTURE_ALLOW_HTTP_ENV, False),
        logout_at_provider=_switch(env, LOGOUT_AT_PROVIDER_ENV, True),
        sync_email=_switch(env, SYNC_EMAIL_ENV, False),
        groups_claim=_groups_claim(env),
        admin_groups=group_names(env, ADMIN_GROUPS_ENV),
        allowed_groups=group_names(env, ALLOWED_GROUPS_ENV),
    )


def _groups_claim(env: Mapping[str, str]) -> str:
    claim = env.get(GROUPS_CLAIM_ENV, "").strip() or DEFAULT_GROUPS_CLAIM
    if len(claim) > 64 or not re.fullmatch(r"[A-Za-z0-9_.:/-]+", claim):
        raise ValueError(f"{GROUPS_CLAIM_ENV} must be a claim name, not {claim!r}")
    return claim
