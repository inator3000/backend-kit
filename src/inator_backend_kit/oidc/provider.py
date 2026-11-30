"""Talking to one OpenID Connect provider: discovery, keys, code, ID token.

Authlib at the protocol level only: its RFC 6749 parameter helpers build the
authorization URL and the token request, its RFC 7636 helper the PKCE
challenge, and its JOSE library (``joserfc``) checks the ID token's
signature. HTTP goes through the kit's own ``httpx`` client; no Authlib
framework integration and no server-side session.

What the ID token must satisfy (OpenID Connect Core 3.1.3.7):

- signed with an asymmetric algorithm the provider announces (RS*, PS*, ES*,
  EdDSA; ``none`` and HS* are refused) by a key of its JWKS;
- ``iss`` equal to the configured issuer, and so the discovery document's;
- ``aud`` containing the client id, and ``azp`` equal to it when ``aud``
  holds several;
- ``exp`` in the future and ``iat`` not in the future, 60 s of leeway;
- ``nonce`` equal to the attempt's, ``sub`` a non-empty string of at most
  255 characters;
- at most ``MAX_ID_TOKEN_BYTES`` long. joserfc's own default (about 128 KB)
  is far too small for a provider that puts the account's picture in the
  token as a ``data:`` URI, as Authentik does with an uploaded avatar: the
  image is base64 in the URI and base64 again in the token. The token
  response, which with Authentik also holds an access token carrying the same
  claims, is read up to ``MAX_TOKEN_RESPONSE_BYTES`` and no further.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx
from authlib.oauth2.rfc6749.parameters import prepare_grant_uri, prepare_token_request
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet
from joserfc.jws import JWSRegistry

from .settings import ProviderSettings

ASYMMETRIC_ALGORITHMS = (
    "RS256", "RS384", "RS512", "PS256", "PS384", "PS512",
    "ES256", "ES384", "ES512", "EdDSA",
)
# What a JWKS needs for any of them (an "oct" key would be HS*).
ASYMMETRIC_KEY_TYPES = ("RSA", "EC", "OKP")
SCOPES = "openid email profile"
LEEWAY_SECONDS = 60
DISCOVERY_TTL_SECONDS = 3600.0
JWKS_TTL_SECONDS = 3600.0
HTTP_TIMEOUT_SECONDS = 10.0
# Discovery and JWKS documents.
MAX_RESPONSE_BYTES = 512 * 1024
# The whole compact ID token: room for a picture of about 550 KB as a data:
# URI (4/3 for the URI's base64, 4/3 again for the token's).
MAX_ID_TOKEN_BYTES = 1024 * 1024
# The token response: the ID token, an access token that may carry the same
# claims (Authentik's does), the JSON around them.
MAX_TOKEN_RESPONSE_BYTES = 4 * MAX_ID_TOKEN_BYTES
# A logout token carries a handful of short claims.
MAX_LOGOUT_TOKEN_BYTES = 16 * 1024
# How old a logout token may be (its ``iat``); the replay guard remembers a
# ``jti`` this long, plus the leeway.
LOGOUT_TOKEN_MAX_AGE_SECONDS = 600
BACKCHANNEL_LOGOUT_EVENT = "http://schemas.openid.net/event/backchannel-logout"
# A key id the JWKS does not have makes it be fetched again at most this
# often: an unauthenticated request must not make the application hammer
# the provider.
JWKS_REFETCH_COOLDOWN_SECONDS = 60.0

logger = logging.getLogger(__name__)


class OidcError(Exception):
    """A sign-in failure; ``code`` is what the login page is told."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason


@dataclass(frozen=True)
class Discovery:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    algorithms: tuple[str, ...]
    # Where RP-initiated logout sends the browser (OpenID Connect RP-Initiated
    # Logout 1.0); None when the provider names none (``logout``).
    end_session_endpoint: str | None = None


@dataclass(frozen=True)
class VerifiedIdentity:
    issuer: str
    subject: str
    email: str | None
    email_verified: bool
    preferred_username: str | None
    name: str | None
    # The ``picture`` claim: where the provider serves the account's picture.
    picture: str | None = None
    # The ``sid`` claim: the provider's session this sign-in belongs to.
    sid: str | None = None
    # The groups claim (``OidcConfig.groups_claim``); None when the token has
    # none (or not a list of names).
    groups: frozenset[str] | None = None


@dataclass(frozen=True)
class LogoutClaims:
    """A verified back-channel logout token (``verify_logout_token``)."""

    issuer: str
    jti: str
    subject: str | None
    sid: str | None


def _b64_json(segment: str) -> dict[str, Any]:
    padded = segment + "=" * (-len(segment) % 4)
    value = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    if not isinstance(value, dict):
        raise ValueError("not an object")
    return value


def _client_basic_auth(client_id: str, secret: str) -> str:
    # RFC 6749 2.3.1: form-urlencode both before Basic.
    raw = f"{quote(client_id, safe='')}:{quote(secret, safe='')}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


class _IdTokenRegistry(JWSRegistry):
    """joserfc's JWS registry with the ID token's size cap as its payload cap
    (header and signature keep joserfc's)."""

    max_payload_length = MAX_ID_TOKEN_BYTES


async def _read_capped(answer: httpx.Response, limit: int) -> bytes | None:
    """The body of a streamed answer, or None once it passes ``limit`` bytes."""

    declared = answer.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        return None
    body = bytearray()
    async for chunk in answer.aiter_bytes():
        body += chunk
        if len(body) > limit:
            return None
    return bytes(body)


@dataclass
class _Cached:
    value: Any
    fetched_at: float


@dataclass
class OidcProviderClient:
    """Discovery and JWKS cached per issuer; one instance per application."""

    transport: httpx.AsyncBaseTransport | None = None
    clock: Any = time.time
    # Accept http:// endpoints (local development only, as for the issuer).
    allow_insecure: bool = False
    _discovery: dict[str, _Cached] = field(default_factory=dict)
    _jwks: dict[str, _Cached] = field(default_factory=dict)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def _http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self.transport,
            timeout=HTTP_TIMEOUT_SECONDS,
            follow_redirects=False,
            headers={"Accept": "application/json"},
        )

    async def _get_json(self, url: str) -> dict[str, Any]:
        try:
            async with self._http() as http:
                answer = await http.get(url)
        except httpx.HTTPError as exc:
            raise OidcError("provider_error", f"GET {url}: {type(exc).__name__}") from exc
        if answer.status_code != 200:
            raise OidcError("provider_error", f"GET {url}: HTTP {answer.status_code}")
        if len(answer.content) > MAX_RESPONSE_BYTES:
            raise OidcError("provider_error", f"GET {url}: response too large")
        try:
            value = answer.json()
        except ValueError as exc:
            raise OidcError("provider_error", f"GET {url}: not JSON") from exc
        if not isinstance(value, dict):
            raise OidcError("provider_error", f"GET {url}: not a JSON object")
        return value

    async def discover(self, issuer: str, *, fresh: bool = False) -> Discovery:
        now = self.clock()
        cached = self._discovery.get(issuer)
        if not fresh and cached and now - cached.fetched_at < DISCOVERY_TTL_SECONDS:
            return cached.value
        document = await self._get_json(
            issuer.rstrip("/") + "/.well-known/openid-configuration"
        )
        if document.get("issuer") != issuer:
            raise OidcError(
                "provider_error",
                f"discovery names issuer {document.get('issuer')!r}, not {issuer!r}",
            )
        endpoints = {}
        for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            value = document.get(name)
            schemes = ("https://", "http://") if self.allow_insecure else ("https://",)
            # The token endpoint gets the client secret: never over plain HTTP.
            if not isinstance(value, str) or not value.startswith(schemes):
                raise OidcError("provider_error", f"discovery has no usable {name}")
            endpoints[name] = value
        announced = document.get("id_token_signing_alg_values_supported") or ["RS256"]
        algorithms = tuple(a for a in ASYMMETRIC_ALGORITHMS if a in announced)
        if not algorithms:
            raise OidcError(
                "provider_error",
                "the provider signs ID tokens with no asymmetric algorithm "
                "(in Authentik: pick a signing key in the provider)",
            )
        end_session = document.get("end_session_endpoint")
        # Optional: a provider without one (or with an unusable one) signs
        # out of the application only, as before.
        if not isinstance(end_session, str) or not end_session.startswith(schemes):
            end_session = None
        discovery = Discovery(
            issuer=issuer, algorithms=algorithms, end_session_endpoint=end_session, **endpoints
        )
        self._discovery[issuer] = _Cached(discovery, now)
        return discovery

    async def keys(self, discovery: Discovery, *, fresh: bool = False) -> KeySet:
        now = self.clock()
        cached = self._jwks.get(discovery.jwks_uri)
        if not fresh and cached and now - cached.fetched_at < JWKS_TTL_SECONDS:
            return cached.value
        document = await self._get_json(discovery.jwks_uri)
        try:
            keys = KeySet.import_key_set(
                {"keys": [k for k in document.get("keys", []) if k.get("use", "sig") == "sig"]}
            )
        except (JoseError, ValueError, TypeError, AttributeError) as exc:
            raise OidcError("provider_error", "the JWKS could not be read") from exc
        self._jwks[discovery.jwks_uri] = _Cached(keys, now)
        return keys

    def authorization_url(
        self,
        discovery: Discovery,
        provider: ProviderSettings,
        *,
        redirect_uri: str,
        state: str,
        nonce: str,
        code_verifier: str,
    ) -> str:
        return prepare_grant_uri(
            discovery.authorization_endpoint,
            provider.client_id,
            "code",
            redirect_uri=redirect_uri,
            scope=SCOPES,
            state=state,
            nonce=nonce,
            code_challenge=create_s256_code_challenge(code_verifier),
            code_challenge_method="S256",
        )

    async def exchange_code(
        self,
        discovery: Discovery,
        provider: ProviderSettings,
        *,
        client_secret: str | None,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> str:
        """The ID token of the code's token response."""

        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        extra: dict[str, str] = {}
        if client_secret:
            headers["Authorization"] = _client_basic_auth(provider.client_id, client_secret)
        else:
            # A public client: PKCE is its proof.
            extra["client_id"] = provider.client_id
        body = prepare_token_request(
            "authorization_code",
            code=code,
            redirect_uri=redirect_uri,
            code_verifier=code_verifier,
            **extra,
        )
        try:
            async with self._http() as http:
                async with http.stream(
                    "POST", discovery.token_endpoint, content=body, headers=headers
                ) as answer:
                    content = await _read_capped(answer, MAX_TOKEN_RESPONSE_BYTES)
        except httpx.HTTPError as exc:
            raise OidcError("provider_error", f"token endpoint: {type(exc).__name__}") from exc
        try:
            document = json.loads(content) if content is not None else None
        except ValueError:
            document = None
        if answer.status_code == 200 and content is None:
            # Tokens this large are refused as a token is.
            raise OidcError(
                "token_invalid",
                f"the token response is larger than {MAX_TOKEN_RESPONSE_BYTES} bytes",
            )
        if answer.status_code != 200:
            # The provider's error code only (invalid_grant, ...); never the body.
            error = ""
            if isinstance(document, dict):
                error = str(document.get("error", ""))[:64]
            raise OidcError(
                "provider_error", f"token endpoint: HTTP {answer.status_code} {error}"
            )
        id_token = document.get("id_token") if isinstance(document, dict) else None
        if not isinstance(id_token, str) or not id_token:
            raise OidcError("token_invalid", "the token response has no id_token")
        return id_token

    async def verify_logout_token(
        self, discovery: Discovery, provider: ProviderSettings, logout_token: str
    ) -> LogoutClaims:
        """A back-channel logout token's claims, checked as OpenID Connect
        Back-Channel Logout 1.0 (2.6) says; ``OidcError`` otherwise."""

        if len(logout_token) > MAX_LOGOUT_TOKEN_BYTES:
            raise OidcError("token_invalid", "the logout token is too large")
        try:
            header = _b64_json(logout_token.split(".", 1)[0])
        except (ValueError, UnicodeDecodeError) as exc:
            raise OidcError("token_invalid", "the logout token is not a JWS") from exc
        if header.get("alg") not in discovery.algorithms:
            raise OidcError("token_invalid", f"algorithm {header.get('alg')!r} refused")
        keys = await self.keys(discovery)
        kid = header.get("kid")
        cached = self._jwks.get(discovery.jwks_uri)
        if (
            kid is not None
            and not any(k.kid == kid for k in keys.keys)
            and (cached is None or self.clock() - cached.fetched_at >= JWKS_REFETCH_COOLDOWN_SECONDS)
        ):
            keys = await self.keys(discovery, fresh=True)
        try:
            registry = JWSRegistry(algorithms=list(discovery.algorithms))
            claims = jwt.decode(logout_token, keys, registry=registry).claims
        except (JoseError, ValueError) as exc:
            raise OidcError("token_invalid", f"signature: {type(exc).__name__}") from exc
        return _checked_logout(
            claims, issuer=discovery.issuer, client_id=provider.client_id, now=self.clock()
        )

    async def verify_id_token(
        self,
        discovery: Discovery,
        provider: ProviderSettings,
        id_token: str,
        *,
        nonce: str,
        groups_claim: str = "groups",
    ) -> VerifiedIdentity:
        if len(id_token) > MAX_ID_TOKEN_BYTES:
            raise OidcError(
                "token_invalid", f"the ID token is larger than {MAX_ID_TOKEN_BYTES} bytes"
            )
        try:
            header = _b64_json(id_token.split(".", 1)[0])
        except (ValueError, UnicodeDecodeError) as exc:
            raise OidcError("token_invalid", "the ID token is not a JWS") from exc
        if header.get("alg") not in discovery.algorithms:
            raise OidcError("token_invalid", f"algorithm {header.get('alg')!r} refused")
        keys = await self.keys(discovery)
        kid = header.get("kid")
        if kid is not None and not any(k.kid == kid for k in keys.keys):
            # A rotated key: fetch the set once more before refusing.
            keys = await self.keys(discovery, fresh=True)
        try:
            # The registry names the algorithms: joserfc ignores ``algorithms`` beside one.
            registry = _IdTokenRegistry(algorithms=list(discovery.algorithms))
            claims = jwt.decode(id_token, keys, registry=registry).claims
        except (JoseError, ValueError) as exc:
            raise OidcError("token_invalid", f"signature: {type(exc).__name__}") from exc
        return _checked_identity(
            claims, issuer=discovery.issuer, client_id=provider.client_id,
            nonce=nonce, now=self.clock(), groups_claim=groups_claim,
        )


def _groups(value: Any) -> frozenset[str] | None:
    """A list of group names (one name alone counts as a list of one).

    None, read as a missing claim, when it is not a list or is a non-empty
    list with no name in it (objects instead of names: a mapping mistake,
    not "in no group"). An empty list is "in no group".
    """

    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return None
    names = frozenset(v for v in value if isinstance(v, str) and v)
    if value and not names:
        return None
    return names


def _checked_identity(
    claims: dict[str, Any],
    *,
    issuer: str,
    client_id: str,
    nonce: str,
    now: float,
    groups_claim: str = "groups",
) -> VerifiedIdentity:
    def refuse(reason: str) -> OidcError:
        return OidcError("token_invalid", reason)

    if claims.get("iss") != issuer:
        raise refuse("iss does not match the issuer")
    audience = claims.get("aud")
    audiences = [audience] if isinstance(audience, str) else audience
    if not isinstance(audiences, list) or client_id not in audiences:
        raise refuse("aud does not name this client")
    if len(audiences) > 1 and claims.get("azp") != client_id:
        raise refuse("azp does not name this client")
    if "azp" in claims and claims["azp"] != client_id:
        raise refuse("azp does not name this client")
    exp, iat = claims.get("exp"), claims.get("iat")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool) or exp + LEEWAY_SECONDS <= now:
        raise refuse("expired")
    if not isinstance(iat, (int, float)) or isinstance(iat, bool) or iat - LEEWAY_SECONDS > now:
        raise refuse("issued in the future")
    presented = claims.get("nonce")
    if not isinstance(presented, str) or presented != nonce:
        raise refuse("nonce does not match")
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject or len(subject) > 255:
        raise refuse("sub missing")
    email = claims.get("email")
    username = claims.get("preferred_username")
    name = claims.get("name")
    picture = claims.get("picture")
    sid = claims.get("sid")
    return VerifiedIdentity(
        issuer=issuer,
        subject=subject,
        email=email if isinstance(email, str) and 0 < len(email) <= 320 else None,
        email_verified=claims.get("email_verified") is True,
        preferred_username=username if isinstance(username, str) else None,
        name=name if isinstance(name, str) else None,
        picture=picture if isinstance(picture, str) and picture else None,
        sid=sid if isinstance(sid, str) and 0 < len(sid) <= 255 else None,
        groups=_groups(claims.get(groups_claim)),
    )


def _short_string(value: Any) -> str | None:
    return value if isinstance(value, str) and 0 < len(value) <= 255 else None


def _checked_logout(
    claims: dict[str, Any], *, issuer: str, client_id: str, now: float
) -> LogoutClaims:
    def refuse(reason: str) -> OidcError:
        return OidcError("token_invalid", reason)

    if claims.get("iss") != issuer:
        raise refuse("iss does not match the issuer")
    audience = claims.get("aud")
    audiences = [audience] if isinstance(audience, str) else audience
    if not isinstance(audiences, list) or client_id not in audiences:
        raise refuse("aud does not name this client")
    iat = claims.get("iat")
    if not isinstance(iat, (int, float)) or isinstance(iat, bool):
        raise refuse("iat missing")
    if iat - LEEWAY_SECONDS > now:
        raise refuse("issued in the future")
    if iat + LOGOUT_TOKEN_MAX_AGE_SECONDS + LEEWAY_SECONDS <= now:
        raise refuse("issued too long ago")
    exp = claims.get("exp")
    if exp is not None and (
        not isinstance(exp, (int, float)) or isinstance(exp, bool) or exp + LEEWAY_SECONDS <= now
    ):
        raise refuse("expired")
    events = claims.get("events")
    if not isinstance(events, dict) or not isinstance(events.get(BACKCHANNEL_LOGOUT_EVENT), dict):
        raise refuse("events does not name a back-channel logout")
    if "nonce" in claims:
        # An ID token is never a logout token.
        raise refuse("a logout token carries no nonce")
    jti = _short_string(claims.get("jti"))
    if jti is None:
        raise refuse("jti missing")
    subject, sid = _short_string(claims.get("sub")), _short_string(claims.get("sid"))
    if subject is None and sid is None:
        raise refuse("neither sub nor sid")
    return LogoutClaims(issuer=issuer, jti=jti, subject=subject, sid=sid)
