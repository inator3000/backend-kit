"""Password hashing, JWT tokens and keyed secret hashing.

Caller passes a `SecurityConfig` (built once at app startup) into the
token-issuing functions. Apps using the standard environment contract can
build it with `security_config_from_env()`.

`hash_secret` keys a hash of a bearer secret (an agent credential, a live
ticket) with a pepper that never reaches the database, so a leaked table
cannot be checked offline. `hash_token` in `tokens` stays a bare SHA-256:
every application's stored API-token hashes depend on it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import functools
from functools import partial
import hashlib
import hmac
import os
import secrets
from typing import Any, TypeVar

import bcrypt
import jwt

from .ids import EntityId


_PasswordResult = TypeVar("_PasswordResult")

MIN_PEPPER_LENGTH = 32
MIN_JWT_SECRET_BYTES = 32


@dataclass(frozen=True)
class SecurityConfig:
    secret: str
    algorithm: str = "HS256"
    access_ttl: timedelta = timedelta(minutes=10)
    refresh_ttl: timedelta = timedelta(days=30)


JWT_HMAC_ALGORITHMS = ("HS256", "HS384", "HS512")
"""The ``JWT_ALGORITHM`` values ``security_config_from_env`` accepts."""


def security_config_from_env() -> SecurityConfig:
    """Build the standard JWT config or fail fast when its secret is weak.

    ``JWT_SECRET`` must hold at least 32 bytes (UTF-8).

    Access tokens live ten minutes unless ``JWT_ACCESS_TTL_MIN`` says
    otherwise; refresh tokens live thirty days unless
    ``JWT_REFRESH_TTL_DAYS`` says otherwise.
    """
    secret = os.environ.get("JWT_SECRET")
    if not secret:
        raise RuntimeError(
            "JWT_SECRET is required; generate one with: openssl rand -hex 32"
        )
    # HS256 signs with this secret: a short one can be brute-forced offline
    # from any token, after which every token can be forged.
    if len(secret.encode("utf-8")) < MIN_JWT_SECRET_BYTES:
        raise RuntimeError(
            f"JWT_SECRET must be at least {MIN_JWT_SECRET_BYTES} bytes; "
            "generate one with: openssl rand -hex 32"
        )

    try:
        access_minutes = int(os.environ.get("JWT_ACCESS_TTL_MIN", "10"))
        refresh_days = int(os.environ.get("JWT_REFRESH_TTL_DAYS", "30"))
    except ValueError as exc:
        raise RuntimeError(
            "JWT_ACCESS_TTL_MIN and JWT_REFRESH_TTL_DAYS must be integers"
        ) from exc
    for name, value in (
        ("JWT_ACCESS_TTL_MIN", access_minutes),
        ("JWT_REFRESH_TTL_DAYS", refresh_days),
    ):
        if value <= 0:
            raise RuntimeError(f"{name} must be a positive integer, got {value}")

    algorithm = os.environ.get("JWT_ALGORITHM", "HS256")
    if algorithm not in JWT_HMAC_ALGORITHMS:
        # The kit signs with one shared secret; any other value starts fine
        # and then fails every sign-in.
        raise RuntimeError(
            f"JWT_ALGORITHM must be one of {', '.join(JWT_HMAC_ALGORITHMS)}, "
            f"got {algorithm!r}"
        )

    return SecurityConfig(
        secret=secret,
        algorithm=algorithm,
        access_ttl=timedelta(minutes=access_minutes),
        refresh_ttl=timedelta(days=refresh_days),
    )


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), hashed.encode())
    except ValueError:
        return False


@functools.cache
def _unknown_user_hash() -> str:
    # Made with hash_password, so it always has the cost of a real stored hash.
    return hash_password(secrets.token_urlsafe(32))


def verify_password_for_unknown_user(password: str) -> bool:
    """Spend a real password verification, then fail.

    Login calls this when no user has the submitted name, so an unknown name
    costs as much as a known one with the wrong password and the response
    time no longer tells which usernames exist.
    """

    verify_password(password, _unknown_user_hash())
    return False


class PasswordWorkLimiter:
    """Run blocking password KDF work off-loop with a hard concurrency bound.

    The semaphore is retained until the worker actually finishes, even when
    the requesting coroutine is cancelled. This prevents disconnected clients
    from releasing capacity early while their bcrypt calls continue in the
    executor. One instance should be shared by every auth and password-reset
    endpoint in an application.
    """

    def __init__(self, max_concurrency: int = 4) -> None:
        if isinstance(max_concurrency, bool) or not 1 <= max_concurrency <= 64:
            raise ValueError("max_concurrency must be between 1 and 64")
        self.max_concurrency = max_concurrency
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._workers: set[asyncio.Future[Any]] = set()

    async def run(
        self,
        operation: Callable[..., _PasswordResult],
        /,
        *args: Any,
    ) -> _PasswordResult:
        await self._semaphore.acquire()
        loop = asyncio.get_running_loop()
        try:
            worker = loop.run_in_executor(None, partial(operation, *args))
        except BaseException:
            self._semaphore.release()
            raise
        self._workers.add(worker)

        def release_capacity(completed: asyncio.Future[Any]) -> None:
            self._workers.discard(worker)
            self._semaphore.release()
            # A cancelled request no longer awaits the executor future. Read
            # its exception here so a broken custom implementation cannot
            # emit an unhandled-future warning during shutdown.
            if not completed.cancelled():
                completed.exception()

        worker.add_done_callback(release_capacity)
        return await asyncio.shield(worker)

    async def hash_password(self, password: str) -> str:
        return await self.run(hash_password, password)

    async def verify_password(self, password: str, hashed: str) -> bool:
        return await self.run(verify_password, password, hashed)

    async def wait_idle(self) -> None:
        """Wait for cancelled-request workers before the event loop closes."""

        while self._workers:
            await asyncio.gather(
                *(asyncio.shield(worker) for worker in tuple(self._workers)),
                return_exceptions=True,
            )


def _make_token(
    cfg: SecurityConfig,
    sub: str,
    token_type: str,
    ttl: timedelta,
    *,
    token_id: str | None = None,
    session_id: EntityId | str | None = None,
    expires_at: datetime | None = None,
) -> str:
    now = datetime.now(timezone.utc)
    if expires_at is not None:
        if expires_at.tzinfo is None or expires_at.utcoffset() is None:
            raise ValueError("Token expires_at must include a timezone")
        resolved_expiry = expires_at.astimezone(timezone.utc)
    else:
        resolved_expiry = now + ttl
    payload = {
        "sub": sub,
        "type": token_type,
        "iat": int(now.timestamp()),
        "exp": int(resolved_expiry.timestamp()),
    }
    if token_id is not None:
        payload["jti"] = token_id
    if session_id is not None:
        payload["sid"] = str(session_id)
    return jwt.encode(payload, cfg.secret, algorithm=cfg.algorithm)


def make_access_token(
    cfg: SecurityConfig,
    user_id: EntityId | str,
    *,
    session_id: EntityId | str | None = None,
) -> str:
    """Issue an access JWT, bound to a browser session when one is given.

    A dependency built with a ``browser_session_model`` accepts the token only
    while that session exists, belongs to ``user_id``, is not revoked and has
    not expired.
    """
    return _make_token(
        cfg,
        str(user_id),
        "access",
        cfg.access_ttl,
        session_id=session_id,
    )


def make_refresh_token(
    cfg: SecurityConfig,
    user_id: EntityId | str,
    *,
    rotate: bool = False,
    token_id: str | None = None,
    session_id: EntityId | str | None = None,
    expires_at: datetime | None = None,
) -> str:
    """Issue a refresh JWT.

    The default preserves the original deterministic-per-second token shape.
    Cookie-session callers opt into ``rotate=True`` so even rapid rotations
    receive a distinct JWT ID and encoded value.
    """
    resolved_token_id = token_id or (secrets.token_urlsafe(18) if rotate else None)
    if session_id is not None and resolved_token_id is None:
        raise ValueError("A browser session refresh token requires a token ID")
    return _make_token(
        cfg,
        str(user_id),
        "refresh",
        cfg.refresh_ttl,
        token_id=resolved_token_id,
        session_id=session_id,
        expires_at=expires_at,
    )


def make_session_family_hint(
    cfg: SecurityConfig,
    user_id: EntityId | str,
    session_id: EntityId | str,
    *,
    expires_at: datetime,
) -> str:
    """Issue a signed, non-refreshable browser-session family hint.

    The companion HttpOnly cookie lets logout identify and revoke a refresh
    family after the rotating refresh cookie itself has expired. It cannot be
    used at the refresh endpoint because its token type is distinct.
    """

    return _make_token(
        cfg,
        str(user_id),
        "browser_session_family",
        timedelta(0),
        session_id=session_id,
        expires_at=expires_at,
    )


def decode_token(
    cfg: SecurityConfig,
    token: str,
    *,
    verify_exp: bool = True,
) -> dict[str, Any] | None:
    try:
        return jwt.decode(
            token,
            cfg.secret,
            algorithms=[cfg.algorithm],
            options={"verify_exp": verify_exp},
        )
    except jwt.PyJWTError:
        return None


def require_pepper(value: str, *, name: str) -> bytes:
    """Validate and encode a configured secret-hashing pepper.

    ``name`` is the setting's name, used only in the error.
    """

    if len(value) < MIN_PEPPER_LENGTH:
        raise RuntimeError(
            f"{name} must be configured with at least {MIN_PEPPER_LENGTH} "
            "characters; generate one with: openssl rand -hex 32"
        )
    return value.encode("utf-8")


def pepper_from_env(
    name: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Read the pepper named ``name``; fail startup when it is weak or absent.

    There is deliberately no fallback to another variable such as
    ``JWT_SECRET``: rotating that secret would silently invalidate every hash
    keyed by it. Changing the pepper itself has the same effect.
    """

    values = os.environ if environ is None else environ
    value = values.get(name, "")
    require_pepper(value, name=name)
    return value


def generate_secret(prefix: str) -> str:
    """Generate a URL-safe bearer secret: ``prefix`` plus 32 random bytes."""

    return f"{prefix}{secrets.token_urlsafe(32)}"


def hash_secret(secret: str, pepper: str, *, pepper_name: str, domain: str) -> str:
    """HMAC-SHA256 of ``domain``, a NUL byte and ``secret``, keyed by ``pepper``.

    The domain keeps one kind of secret from verifying as another under the
    same pepper. The hex digest is what applications store, so this format
    never changes: it matches the Steaminator and Cheatinator copies byte
    for byte.
    """

    if "\0" in domain:
        raise ValueError("A secret-hashing domain must not contain a NUL byte")
    key = require_pepper(pepper, name=pepper_name)
    message = domain.encode("ascii") + b"\0" + secret.encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()
