"""What the single sign-on service needs of the outside world.

:class:`OidcProviderPort` is the identity provider; ``OidcProviderClient``
(``provider``) is its adapter over HTTP. :class:`SessionIssuer` starts a
browser session for an account in the command's transaction (the kit's
browser-session runtime).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol

from joserfc.jwk import KeySet
from sqlalchemy.ext.asyncio import AsyncSession

from .._auth_session_values import SessionClient, SessionSignIn
from .provider import Discovery, LogoutClaims, VerifiedIdentity
from .settings import ProviderSettings


class OidcProviderPort(Protocol):
    async def discover(self, issuer: str, *, fresh: bool = False) -> Discovery: ...

    async def keys(self, discovery: Discovery, *, fresh: bool = False) -> KeySet: ...

    def authorization_url(
        self,
        discovery: Discovery,
        provider: ProviderSettings,
        *,
        redirect_uri: str,
        state: str,
        nonce: str,
        code_verifier: str,
    ) -> str: ...

    async def exchange_code(
        self,
        discovery: Discovery,
        provider: ProviderSettings,
        *,
        client_secret: str | None,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> str: ...

    async def verify_id_token(
        self,
        discovery: Discovery,
        provider: ProviderSettings,
        id_token: str,
        *,
        nonce: str,
        groups_claim: str = "groups",
    ) -> VerifiedIdentity: ...

    async def verify_logout_token(
        self, discovery: Discovery, provider: ProviderSettings, logout_token: str
    ) -> LogoutClaims: ...


class SessionIssuer(Protocol):
    async def __call__(
        self,
        user_id: Any,
        db: AsyncSession,
        *,
        client: SessionClient | None = None,
        sign_in: SessionSignIn | None = None,
    ) -> tuple[str, datetime]: ...
