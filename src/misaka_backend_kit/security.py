"""Password hashing + JWT tokens.

Caller passes a `SecurityConfig` (built once at app startup) into the
token-issuing functions, so the kit never reads `os.environ` itself.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import bcrypt
import jwt


@dataclass(frozen=True)
class SecurityConfig:
    secret: str
    algorithm: str = "HS256"
    access_ttl: timedelta = timedelta(minutes=60)
    refresh_ttl: timedelta = timedelta(days=30)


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


def make_access_token(cfg: SecurityConfig, user_id: int | str) -> str:
    return _make_token(cfg, str(user_id), "access", cfg.access_ttl)


def make_refresh_token(cfg: SecurityConfig, user_id: int | str) -> str:
    return _make_token(cfg, str(user_id), "refresh", cfg.refresh_ttl)


def decode_token(cfg: SecurityConfig, token: str) -> dict[str, Any] | None:
    try:
        return jwt.decode(token, cfg.secret, algorithms=[cfg.algorithm])
    except jwt.PyJWTError:
        return None
