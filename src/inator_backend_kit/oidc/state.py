"""The short cookie that carries one sign-in attempt from /start to /callback.

The browser leaves for the identity provider and comes back on a cross-site
top-level GET. The strict refresh cookie is not sent on that request, so the
attempt's secrets travel in their own cookie: ``SameSite=Lax``, ``Path`` set
to the provider's callback path only, ten minutes, HttpOnly, and an HS256 JWT
signed with a key derived from the kit's JWT secret (so it is no access or
refresh token, and those are not one of these).

It holds the ``state`` the callback must echo, the ID token's ``nonce``, the
PKCE verifier, the intent (``login`` or ``link``), for a link the account it
links to, the safe ``next`` path and the provider slug. The callback clears
it whatever happens, and remembers the state it consumed until the cookie
would have expired, so one cookie is accepted once per process; the
provider's code is single-use and bound to the PKCE verifier besides.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Lock
from time import monotonic
from typing import Literal

import jwt

STATE_COOKIE_NAME = "inator_oidc_state"
STATE_TTL = timedelta(minutes=10)
_KEY_LABEL = b"inator-backend-kit/oidc-state"
_AUDIENCE = "inator-oidc-state"

Intent = Literal["login", "link"]


def state_signing_key(jwt_secret: str) -> bytes:
    """A key for the state cookie only, derived from the kit's JWT secret."""

    return hmac.new(jwt_secret.encode("utf-8"), _KEY_LABEL, hashlib.sha256).digest()


@dataclass(frozen=True)
class SignInAttempt:
    state: str
    nonce: str
    code_verifier: str
    slug: str
    intent: Intent = "login"
    user_id: str | None = None
    next_path: str = "/"

    @classmethod
    def new(
        cls,
        *,
        slug: str,
        intent: Intent = "login",
        user_id: str | None = None,
        next_path: str = "/",
    ) -> "SignInAttempt":
        return cls(
            state=secrets.token_urlsafe(32),
            nonce=secrets.token_urlsafe(32),
            # RFC 7636: 43 to 128 characters of the unreserved set.
            code_verifier=secrets.token_urlsafe(64),
            slug=slug,
            intent=intent,
            user_id=user_id,
            next_path=next_path,
        )


def seal(attempt: SignInAttempt, key: bytes, *, now: datetime | None = None) -> str:
    issued = now or datetime.now(timezone.utc)
    claims = {
        "aud": _AUDIENCE,
        "iat": int(issued.timestamp()),
        "exp": int((issued + STATE_TTL).timestamp()),
        "st": attempt.state,
        "nn": attempt.nonce,
        "cv": attempt.code_verifier,
        "sl": attempt.slug,
        "in": attempt.intent,
        "nx": attempt.next_path,
    }
    if attempt.user_id is not None:
        claims["us"] = attempt.user_id
    return jwt.encode(claims, key, algorithm="HS256")


def unseal(token: str | None, key: bytes) -> SignInAttempt | None:
    """The attempt in a cookie this kit signed and that has not expired."""

    if not token or len(token) > 4096:
        return None
    try:
        claims = jwt.decode(token, key, algorithms=["HS256"], audience=_AUDIENCE)
    except jwt.PyJWTError:
        return None
    try:
        intent = claims["in"]
        if intent not in ("login", "link"):
            return None
        user_id = claims.get("us")
        if intent == "link" and not isinstance(user_id, str):
            return None
        return SignInAttempt(
            state=str(claims["st"]),
            nonce=str(claims["nn"]),
            code_verifier=str(claims["cv"]),
            slug=str(claims["sl"]),
            intent=intent,
            user_id=user_id,
            next_path=str(claims["nx"]),
        )
    except KeyError:
        return None


def states_match(expected: str, presented: str | None) -> bool:
    return presented is not None and hmac.compare_digest(
        expected.encode("utf-8"), presented.encode("utf-8")
    )


class ConsumedStates:
    """States already redeemed in this process, until their cookie expires."""

    def __init__(self, *, ttl: timedelta = STATE_TTL, max_entries: int = 10_000) -> None:
        self._ttl = ttl.total_seconds()
        self._max = max_entries
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._lock = Lock()

    def consume(self, state: str) -> bool:
        """True the first time ``state`` is seen; False on a replay."""

        now = monotonic()
        digest = hashlib.sha256(state.encode("utf-8")).hexdigest()
        with self._lock:
            while self._seen:
                oldest, seen_at = next(iter(self._seen.items()))
                if now - seen_at < self._ttl and len(self._seen) < self._max:
                    break
                del self._seen[oldest]
            if digest in self._seen:
                return False
            self._seen[digest] = now
            return True

    def release(self, state: str) -> None:
        """Forget ``state``: what it was consumed for did not happen."""

        digest = hashlib.sha256(state.encode("utf-8")).hexdigest()
        with self._lock:
            self._seen.pop(digest, None)
