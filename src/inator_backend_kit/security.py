"""Password hashing + JWT tokens.

Caller passes a `SecurityConfig` (built once at app startup) into the
token-issuing functions. Apps using the standard environment contract can
build it with `security_config_from_env()`.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
from typing import Any

import bcrypt
import jwt

from .ids import EntityId


@dataclass(frozen=True)
class SecurityConfig:
    secret: str
    algorithm: str = "HS256"
    access_ttl: timedelta = timedelta(minutes=60)
    refresh_ttl: timedelta = timedelta(days=30)


def security_config_from_env() -> SecurityConfig:
    """Build the standard JWT config or fail fast when its secret is absent."""
    secret = os.environ.get("JWT_SECRET")
    if not secret:
        raise RuntimeError(
            "JWT_SECRET is required; generate one with: openssl rand -hex 32"
        )

    try:
        access_minutes = int(os.environ.get("JWT_ACCESS_TTL_MIN", "60"))
        refresh_days = int(os.environ.get("JWT_REFRESH_TTL_DAYS", "30"))
    except ValueError as exc:
        raise RuntimeError(
            "JWT_ACCESS_TTL_MIN and JWT_REFRESH_TTL_DAYS must be integers"
        ) from exc

    return SecurityConfig(
        secret=secret,
        algorithm=os.environ.get("JWT_ALGORITHM", "HS256"),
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


def _make_token(cfg: SecurityConfig, sub: str, token_type: str, ttl: timedelta) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": sub,
        "type": token_type,
        "iat": int(now.timestamp()),
        "exp": int((now + ttl).timestamp()),
    }
    return jwt.encode(payload, cfg.secret, algorithm=cfg.algorithm)


def make_access_token(cfg: SecurityConfig, user_id: EntityId | str) -> str:
    return _make_token(cfg, str(user_id), "access", cfg.access_ttl)


def make_refresh_token(cfg: SecurityConfig, user_id: EntityId | str) -> str:
    return _make_token(cfg, str(user_id), "refresh", cfg.refresh_ttl)


def decode_token(cfg: SecurityConfig, token: str) -> dict[str, Any] | None:
    try:
        return jwt.decode(token, cfg.secret, algorithms=[cfg.algorithm])
    except jwt.PyJWTError:
        return None
