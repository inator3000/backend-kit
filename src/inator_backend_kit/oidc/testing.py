"""A fake OpenID Connect provider for tests: no network, a local JWKS.

``FakeOidcProvider`` answers discovery, JWKS and the token endpoint through an
``httpx.MockTransport`` (pass ``provider.transport`` as
``OidcConfig.transport``) and plays the browser's visit to the authorization
endpoint with ``authorize``::

    idp = FakeOidcProvider()
    start = await client.get("/api/auth/oidc/authentik/start")
    code_url = idp.authorize(start.headers["location"], subject="u-1")
    done = await client.get(code_url)            # the callback

The token endpoint checks what a real one checks: the code is single-use,
belongs to this client and redirect URI, and the PKCE verifier matches the
S256 challenge; with ``client_secret`` set it requires HTTP Basic client
authentication. Discovery names an ``end_session_endpoint`` as Authentik's
does (``discovery_overrides={"end_session_endpoint": None}`` names none).
``id_token_claims`` and ``sign_with`` let a test hand out a
token that must be refused (wrong audience, nonce, key, algorithm...).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from joserfc import jwt
from joserfc.jwk import KeySet, OctKey, RSAKey

DEFAULT_ISSUER = "https://idp.test/application/o/app/"


def _s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@dataclass
class _Grant:
    client_id: str
    redirect_uri: str
    challenge: str
    nonce: str | None
    claims: dict[str, Any]


@dataclass
class FakeOidcProvider:
    issuer: str = DEFAULT_ISSUER
    client_id: str = "app-client"
    client_secret: str | None = None
    algorithms: tuple[str, ...] = ("RS256",)
    # A kid of its own, as a real provider gives each key: an application's
    # JWKS cache outlives one test, and a second provider reusing the first's
    # kid would be checked against the first's cached key.
    key: RSAKey = field(default_factory=lambda: _signing_key())
    # Changes to every ID token from now on (None deletes the claim).
    id_token_claims: dict[str, Any] = field(default_factory=dict)
    # Sign ID tokens with this key and header instead (bad-signature tests).
    sign_with: Any = None
    sign_header: dict[str, Any] | None = None
    # Hand out the access token as Authentik does: a JWT carrying the ID
    # token's claims, so a large claim is in the token response twice.
    access_token_with_claims: bool = False
    # Make an endpoint fail: {"discovery": 500, "token": 400, ...}.
    failures: dict[str, int] = field(default_factory=dict)
    # Make an endpoint answer only after so many seconds: {"discovery": 30}.
    delays: dict[str, float] = field(default_factory=dict)
    discovery_overrides: dict[str, Any] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    _codes: dict[str, _Grant] = field(default_factory=dict)

    @property
    def base(self) -> str:
        return self.issuer.rstrip("/")

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle_async)

    async def _handle_async(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.rstrip("/")
        base_path = urlsplit(self.base).path
        endpoint = {
            base_path + "/.well-known/openid-configuration": "discovery",
            base_path + "/jwks": "jwks",
            base_path + "/token": "token",
        }.get(path)
        if endpoint in self.delays:
            await asyncio.sleep(self.delays[endpoint])
        return self._handle(request)

    def jwks(self) -> dict[str, Any]:
        return KeySet([self.key]).as_dict(private=False)

    def rotate_key(self) -> None:
        self.key = _signing_key()

    def authorize(
        self,
        authorization_url: str,
        *,
        subject: str = "subject-1",
        email: str | None = "user@example.org",
        email_verified: bool = True,
        preferred_username: str | None = "fake-user",
        deny: bool = False,
        sid: str | None = None,
        groups: list[str] | None = None,
        groups_claim: str = "groups",
    ) -> str:
        """The callback URL a browser would be sent to after signing in here."""

        query = {k: v[0] for k, v in parse_qs(urlsplit(authorization_url).query).items()}
        assert query.get("response_type") == "code", query
        assert query.get("code_challenge_method") == "S256", query
        assert "openid" in query.get("scope", "").split(), query
        redirect_uri = query["redirect_uri"]
        if deny:
            params = {"error": "access_denied", "state": query.get("state", "")}
            return f"{redirect_uri}?{urlencode(params)}"
        code = secrets.token_urlsafe(24)
        claims: dict[str, Any] = {"sub": subject, "preferred_username": preferred_username}
        if sid is not None:
            # Authentik's: a digest of its own session, the same in the
            # logout token that ends it.
            claims["sid"] = sid
        if groups is not None:
            # Authentik sends the account's group names with ``profile``.
            claims[groups_claim] = groups
        if email is not None:
            claims["email"] = email
            claims["email_verified"] = email_verified
        self._codes[code] = _Grant(
            client_id=query["client_id"],
            redirect_uri=redirect_uri,
            challenge=query["code_challenge"],
            nonce=query.get("nonce"),
            claims=claims,
        )
        return f"{redirect_uri}?{urlencode({'code': code, 'state': query.get('state', '')})}"

    def make_id_token(self, grant: _Grant) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "aud": grant.client_id,
            "iat": now,
            "exp": now + 300,
            "nonce": grant.nonce,
            **grant.claims,
        }
        for name, value in self.id_token_claims.items():
            if value is None:
                claims.pop(name, None)
            else:
                claims[name] = value
        claims = {k: v for k, v in claims.items() if v is not None}
        # A header without a kid names the provider's own key.
        header = {"alg": "RS256", "kid": self.key.kid, **(self.sign_header or {})}
        key = self.sign_with if self.sign_with is not None else self.key
        algorithms = [header["alg"]]
        if isinstance(key, OctKey):
            from joserfc.jws import JWSRegistry

            return jwt.encode(header, claims, key, algorithms=algorithms,
                              registry=JWSRegistry(algorithms=algorithms))
        return jwt.encode(header, claims, key, algorithms=algorithms)

    def logout_token(
        self,
        *,
        subject: str | None = None,
        sid: str | None = None,
        header: dict[str, Any] | None = None,
        **claims: Any,
    ) -> str:
        """A back-channel logout token as Authentik sends one (``typ``
        ``logout+jwt``, ``iss``, ``aud``, ``iat``, ``exp``, ``jti``,
        ``events``, ``sub``/``sid``); ``claims`` change it (None deletes)."""

        now = int(time.time())
        body: dict[str, Any] = {
            "iss": self.issuer,
            "aud": self.client_id,
            "iat": now,
            "exp": now + 300,
            "jti": secrets.token_hex(16),
            "events": {"http://schemas.openid.net/event/backchannel-logout": {}},
            "sub": subject,
            "sid": sid,
        }
        body.update(claims)
        body = {k: v for k, v in body.items() if v is not None}
        jws_header = {"alg": "RS256", "kid": self.key.kid, "typ": "logout+jwt", **(header or {})}
        key = self.sign_with if self.sign_with is not None else self.key
        return jwt.encode(jws_header, body, key, algorithms=[jws_header["alg"]])

    def _json(self, status: int, body: Any) -> httpx.Response:
        return httpx.Response(status, content=json.dumps(body).encode(),
                              headers={"Content-Type": "application/json"})

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        base_path = urlsplit(self.base).path
        if path == base_path + "/.well-known/openid-configuration":
            if "discovery" in self.failures:
                return self._json(self.failures["discovery"], {"error": "boom"})
            document = {
                "issuer": self.issuer,
                "authorization_endpoint": self.base + "/authorize",
                "token_endpoint": self.base + "/token",
                "jwks_uri": self.base + "/jwks",
                # As Authentik's: /application/o/<slug>/end-session/.
                "end_session_endpoint": self.base + "/end-session/",
                "id_token_signing_alg_values_supported": list(self.algorithms),
                "response_types_supported": ["code"],
                "code_challenge_methods_supported": ["S256"],
                **self.discovery_overrides,
            }
            return self._json(200, document)
        if path == base_path + "/jwks":
            if "jwks" in self.failures:
                return self._json(self.failures["jwks"], {"error": "boom"})
            return self._json(200, self.jwks())
        if path == base_path + "/token" and request.method == "POST":
            if "token" in self.failures:
                return self._json(self.failures["token"], {"error": "server_error"})
            return self._token(request)
        return self._json(404, {"error": "not_found"})

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if form.get("grant_type") != "authorization_code":
            return self._json(400, {"error": "unsupported_grant_type"})
        client_id = form.get("client_id")
        if self.client_secret is not None:
            expected = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
            if request.headers.get("authorization") != f"Basic {expected}":
                return self._json(401, {"error": "invalid_client"})
            client_id = self.client_id
        grant = self._codes.pop(form.get("code", ""), None)
        if grant is None or grant.client_id != client_id:
            return self._json(400, {"error": "invalid_grant"})
        if grant.redirect_uri != form.get("redirect_uri"):
            return self._json(400, {"error": "invalid_grant"})
        if _s256(form.get("code_verifier", "")) != grant.challenge:
            return self._json(400, {"error": "invalid_grant"})
        id_token = self.make_id_token(grant)
        return self._json(200, {
            # Signed as the ID token is; nobody reads it but its size counts.
            "access_token": id_token if self.access_token_with_claims else secrets.token_urlsafe(16),
            "token_type": "Bearer",
            "expires_in": 300,
            "id_token": id_token,
        })


def _signing_key() -> RSAKey:
    return RSAKey.generate_key(
        2048, parameters={"kid": f"fake-{secrets.token_hex(4)}", "use": "sig", "alg": "RS256"}
    )


def other_rsa_key() -> RSAKey:
    """A key the provider's JWKS does not hold; tokens it signs still name the provider's kid."""

    return _signing_key()

