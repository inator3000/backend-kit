"""Signing out at the provider too (OpenID Connect RP-Initiated Logout 1.0).

When a browser signs out of a session that single sign-on started,
``POST /auth/logout`` ends the application's session as always and then
answers ``provider_logout_url``: the provider's ``end_session_endpoint``
(from discovery) with

- ``client_id``: which application signs out, and
- ``post_logout_redirect_uri``: the application's login page
  (``BROWSER_SESSION_PUBLIC_ORIGIN`` + ``OidcConfig.login_path``).

The single-page application sends the browser there (ui-kit's sign-out does).
Nothing else changes: a session that signed in with a password, a provider
whose discovery names no ``end_session_endpoint`` (or cannot be reached),
SSO switched off, or ``OIDC_LOGOUT_AT_PROVIDER=off`` answer no URL and sign
out of the application only.

Why ``client_id`` and no ``id_token_hint``: keeping the ID token means storing
a credential per session, and a provider may make it very large (Authentik
puts an uploaded avatar in ``picture`` as a ``data:`` URI, up to the kit's
1 MiB cap), far past what a URL can carry. ``client_id`` is what RP-Initiated
Logout 1.0 offers for exactly this, and nothing is stored.

What the provider then does is its own choice. Authentik shows its page
"You've logged out of <application>" (back to the overview, log out of
authentik, log back into the application) when the provider has no
post-logout redirect URIs registered. Authentik accepts a registered
``post_logout_redirect_uri`` only together with ``id_token_hint``, so leave
"Post logout redirect URIs" empty there (docs/oidc.md). A provider that
accepts ``client_id`` (Keycloak, for one) returns the browser to the login
page once that URI is registered with it.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from urllib.parse import urlencode

from .config import OidcConfig, provider_client_for
from .provider import OidcError, OidcProviderClient

logger = logging.getLogger(__name__)

# The sign-out has ended the application's session already: a provider that
# hangs may hold its answer this long and no longer. Discovery is normally
# cached from the sign-in (one client per application), so this is the rare
# cold fetch.
DISCOVERY_TIMEOUT_SECONDS = 3.0


@dataclass
class ProviderLogout:
    """Where a browser signing out of a single sign-on session goes next."""

    oidc: OidcConfig
    # The application's public origin (``BROWSER_SESSION_PUBLIC_ORIGIN``).
    origin: str
    # The application's client of the provider (``provider_client_for``),
    # shared with sign-in; None makes one.
    client: OidcProviderClient | None = None

    def __post_init__(self) -> None:
        self.origin = self.origin.rstrip("/")
        if self.client is None:
            self.client = provider_client_for(self.oidc)

    @property
    def post_logout_redirect_uri(self) -> str:
        return self.origin + self.oidc.login_path

    async def url(self) -> str | None:
        """The end-session URL, or None to sign out of the application only.

        Never raises: the application's session is already ended, and a
        provider that cannot be reached must not make sign-out fail.
        """

        provider = self.oidc.enabled_provider()
        if provider is None or not self.oidc.logout_at_provider:
            return None
        assert self.client is not None
        timeout = DISCOVERY_TIMEOUT_SECONDS
        try:
            discovery = await asyncio.wait_for(self.client.discover(provider.issuer), timeout)
        except OidcError as exc:
            logger.warning("SSO sign-out (%s): %s", provider.issuer, exc.reason)
            return None
        except TimeoutError:
            logger.warning(
                "SSO sign-out (%s): discovery took over %.1f s", provider.issuer, timeout
            )
            return None
        endpoint = discovery.end_session_endpoint
        if endpoint is None:
            return None
        query = urlencode(
            {
                "client_id": provider.client_id,
                "post_logout_redirect_uri": self.post_logout_redirect_uri,
            }
        )
        return f"{endpoint}{'&' if '?' in endpoint else '?'}{query}"


def provider_logout_for(
    oidc: OidcConfig, public_origin: str | None, *, client: OidcProviderClient | None = None
) -> ProviderLogout | None:
    """The sign-out step at the provider, or None where there can be none."""

    if public_origin is None:
        return None
    return ProviderLogout(oidc=oidc, origin=public_origin, client=client)
