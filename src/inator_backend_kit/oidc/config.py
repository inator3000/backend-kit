"""What single sign-on needs besides the ``AuthConfig``, and where it comes from."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from ..outbound_targets import AddressResolver, OutboundTargetPolicy, outbound_policy_from_env
from ..password_login import PasswordLoginPolicy, break_glass_from_env
from .pictures import PICTURE_MAX_BYTES, PICTURE_TIMEOUT_SECONDS
from .provider import OidcProviderClient
from .settings import (
    DEFAULT_GROUPS_CLAIM,
    PICTURE_POLICY_PREFIX,
    ProviderSettings,
    sso_settings_from_env,
)


@dataclass
class OidcConfig:
    """What single sign-on needs besides the ``AuthConfig``.

    identity_model:   the application's ``*OidcIdentityMixin`` model.
    provider:         the provider (``OIDC_ISSUER``, ``OIDC_CLIENT_ID``,
                      ``OIDC_BUTTON_LABEL``, ``OIDC_ENABLED``); None: no SSO.
    client_secret:    the confidential client's secret (``OIDC_CLIENT_SECRET``);
                      None makes a public client that proves itself by PKCE.
    registration:     create an account on an unknown identity's first
                      sign-in (``OIDC_AUTO_REGISTER``).
    password_login:   password sign-in for the instance (``PASSWORD_LOGIN``),
                      subject to the lockout guard.
    api_prefix:       where the application mounts the kit's routers; the
                      redirect URI is ``public_origin + api_prefix +
                      /auth/oidc/<slug>/callback``.
    login_path:       the SPA's sign-in page, told ``?sso_error=<code>``.
    account_path:     the SPA's account settings, told ``?sso_link=<code>``.
    transport:        an ``httpx`` transport for the provider (tests pass the
                      fake provider of ``inator_backend_kit.oidc.testing``).
    allow_insecure_issuer:
                      accept ``http://`` issuers and endpoints (local
                      development only).
    avatar_model:     the application's avatar model; None takes
                      ``create_auth_bundle(avatar_model=...)``.
                      The ``sync_picture`` and ``picture_*`` values are read
                      at each sign-in, as ``provider`` is.
    sync_picture:     store the ID token's ``picture`` as the account's
                      avatar at each sign-in (``OIDC_SYNC_PICTURE``, on by
                      default), when the identity model has
                      ``OidcIdentityPictureMixin`` and there is an avatar
                      model; ``pictures`` says how.
    picture_policy:   where a picture may be fetched from: public addresses
                      (``OIDC_PICTURE_ALLOWED_NETWORKS`` /
                      ``_BLOCKED_NETWORKS`` / ``_NAT64_NETWORKS``).
    picture_allow_http:
                      fetch ``http://`` pictures too
                      (``OIDC_PICTURE_ALLOW_HTTP``, local development only).
    picture_timeout_seconds, picture_max_bytes:
                      the whole fetch's time and the largest picture read.
    logout_at_provider:
                      signing out of a session single sign-on started
                      sends the browser on to the provider's end-session
                      endpoint (``OIDC_LOGOUT_AT_PROVIDER``, on by default;
                      ``logout``).
    groups_claim:     the ID token claim listing the account's groups
                      (``OIDC_GROUPS_CLAIM``, default ``groups``).
    admin_groups:     groups whose members are admins (``OIDC_ADMIN_GROUPS``);
                      None: single sign-on does not manage admins (``roles``).
    allowed_groups:   groups whose members may sign in with single sign-on
                      (``OIDC_ALLOWED_GROUPS``); None: anyone.
    sync_email:       each single sign-on copies the provider's verified
                      email to the account unless another account has it
                      (``OIDC_SYNC_EMAIL``, off by default).
    """

    identity_model: type
    provider: ProviderSettings | None = None
    client_secret: str | None = None
    registration: bool = False
    password_login: bool = True
    api_prefix: str = "/api"
    login_path: str = "/login"
    account_path: str = "/settings/account"
    transport: httpx.AsyncBaseTransport | None = None
    allow_insecure_issuer: bool = False
    clock: Callable[[], float] = time.time
    avatar_model: type | None = None
    sync_picture: bool = True
    picture_policy: OutboundTargetPolicy = field(default_factory=OutboundTargetPolicy)
    picture_allow_http: bool = False
    picture_timeout_seconds: float = PICTURE_TIMEOUT_SECONDS
    picture_max_bytes: int = PICTURE_MAX_BYTES
    # The picture policy's resolver, for tests only (None: the system's).
    picture_resolve: AddressResolver | None = None
    logout_at_provider: bool = True
    sync_email: bool = False
    groups_claim: str = DEFAULT_GROUPS_CLAIM
    admin_groups: frozenset[str] | None = None
    allowed_groups: frozenset[str] | None = None

    def enabled_provider(self, slug: str | None = None) -> ProviderSettings | None:
        """The provider while it is enabled (and named ``slug``, if given)."""

        provider = self.provider
        if provider is None or not provider.enabled:
            return None
        if slug is not None and provider.slug != slug:
            return None
        return provider


def oidc_config_from_env(identity_model: type, **overrides: Any) -> OidcConfig:
    """``OidcConfig`` from the environment (``settings``); raises ``ValueError``
    naming the variable that cannot be used, so the application stops at startup."""

    settings = sso_settings_from_env(
        allow_insecure_issuer=bool(overrides.get("allow_insecure_issuer", False))
    )
    values: dict[str, Any] = {
        "provider": settings.provider,
        "client_secret": settings.client_secret,
        "registration": settings.registration,
        "password_login": settings.password_login,
        "sync_picture": settings.sync_picture,
        "picture_allow_http": settings.picture_allow_http,
        "logout_at_provider": settings.logout_at_provider,
        "sync_email": settings.sync_email,
        "groups_claim": settings.groups_claim,
        "admin_groups": settings.admin_groups,
        "allowed_groups": settings.allowed_groups,
    }
    if "picture_policy" not in overrides:
        try:
            values["picture_policy"] = outbound_policy_from_env(PICTURE_POLICY_PREFIX)
        except RuntimeError as exc:
            raise ValueError(str(exc)) from None
    values.update(overrides)
    return OidcConfig(identity_model=identity_model, **values)


def provider_client_for(oidc: OidcConfig) -> OidcProviderClient:
    """The application's one client of the provider: its discovery and JWKS
    caches serve sign-in and sign-out alike."""

    return OidcProviderClient(
        transport=oidc.transport, clock=oidc.clock, allow_insecure=oidc.allow_insecure_issuer
    )


def password_login_policy_for(oidc: OidcConfig, user_model: type) -> PasswordLoginPolicy:
    """The password sign-in policy single sign-on brings (``password_login``)."""

    provider = oidc.enabled_provider()
    return PasswordLoginPolicy(
        switched_on=oidc.password_login,
        break_glass=break_glass_from_env(),
        sso_issuer=provider.issuer if provider is not None else None,
        identity_model=oidc.identity_model,
        user_model=user_model,
    )


def safe_next_path(value: str | None) -> str:
    """A same-origin path to land on after sign-in; ``/`` for anything else."""

    if (
        not value
        or len(value) > 512
        or not value.startswith("/")
        or value.startswith(("//", "/\\"))
        or any(ch in value for ch in "\\\r\n\t")
        or any(ord(ch) < 0x20 for ch in value)
    ):
        return "/"
    return value
