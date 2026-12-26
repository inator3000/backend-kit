"""Browser-session configuration and persistence lifecycle helpers.

This internal module keeps cookie/origin policy and bounded session cleanup
separate from the FastAPI router implementation.  Public imports remain in
``inator_backend_kit.auth``.
"""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urlsplit

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession


_COOKIE_NAME_PATTERN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def _normalize_browser_origin(origin: str) -> str:
    if not isinstance(origin, str):
        raise TypeError("Browser session origins must be strings")
    if not origin or origin != origin.strip():
        raise ValueError(
            "Browser session origins must be non-empty and have no whitespace"
        )
    try:
        parsed = urlsplit(origin)
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid browser session origin: {origin!r}") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "Browser session origins must be exact http(s) origins without "
            f"a path: {origin!r}"
        )
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = 80 if scheme == "http" else 443
    authority = host if port in {None, default_port} else f"{host}:{port}"
    return f"{scheme}://{authority}"


def _is_local_browser_host(host: str) -> bool:
    normalized = host.rstrip(".").lower()
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        address = None
    if address is not None:
        return address.is_loopback or address.is_private or address.is_link_local
    if normalized.isdigit() or (
        normalized.startswith("0x")
        and len(normalized) > 2
        and all(character in "0123456789abcdef" for character in normalized[2:])
    ):
        return False
    return (
        normalized == "localhost"
        or normalized.endswith(".localhost")
        or normalized.endswith(".local")
        or normalized.endswith(".lan")
        or normalized == "home.arpa"
        or normalized.endswith(".home.arpa")
        or "." not in normalized
    )


def _require_local_http_origin(origin: str) -> None:
    parsed = urlsplit(origin)
    if parsed.scheme == "http" and not _is_local_browser_host(parsed.hostname or ""):
        raise ValueError(
            "Insecure browser session HTTP origins must use a local/LAN host"
        )


_REFRESH_REUSE_GRACE_MAX = timedelta(seconds=60)


@dataclass(frozen=True)
class BrowserSessionConfig:
    """Opt-in HttpOnly refresh-cookie contract for browser applications.

    The access JWT remains a response-body bearer token and should be kept in
    browser memory. The refresh JWT is only delivered through an HttpOnly
    cookie scoped to the auth endpoint prefix.

    Production defaults are intentionally strict. Local HTTP development must
    explicitly set both ``secure=False`` and ``allow_insecure_dev=True`` so a
    production deployment cannot silently weaken the cookie through one flag.
    """

    cookie_name: str = "inator_refresh_token"
    cookie_path: str = "/api/auth"
    secure: bool = True
    allow_insecure_dev: bool = False
    same_site: Literal["strict", "lax"] = "strict"
    allowed_origins: tuple[str, ...] = ()
    public_origin: str | None = None
    session_model: type | None = None
    family_cookie_name: str | None = None
    family_cookie_grace: timedelta = timedelta(minutes=5)
    # How long after a refresh the token it replaced still gets the same
    # successor, instead of ending the session as a replay: the answer with
    # the new cookie is lost when the page reloads before it arrives.
    refresh_reuse_grace: timedelta = timedelta(0)
    cleanup_interval: timedelta | None = timedelta(minutes=15)
    cleanup_retention: timedelta = timedelta(days=7)
    cleanup_batch_size: int = 500

    def __post_init__(self) -> None:
        if not _COOKIE_NAME_PATTERN.fullmatch(self.cookie_name):
            raise ValueError("cookie_name must be a valid HTTP cookie name")
        family_cookie_name = self.family_cookie_name or f"{self.cookie_name}_family"
        if not _COOKIE_NAME_PATTERN.fullmatch(family_cookie_name):
            raise ValueError("family_cookie_name must be a valid HTTP cookie name")
        if family_cookie_name == self.cookie_name:
            raise ValueError("family_cookie_name must differ from cookie_name")
        object.__setattr__(self, "family_cookie_name", family_cookie_name)
        if self.family_cookie_grace <= timedelta(0):
            raise ValueError("family_cookie_grace must be positive")
        if not timedelta(0) <= self.refresh_reuse_grace <= _REFRESH_REUSE_GRACE_MAX:
            raise ValueError("refresh_reuse_grace must be between 0 and 60 seconds")
        if self.cleanup_interval is not None and self.cleanup_interval <= timedelta(0):
            raise ValueError("cleanup_interval must be positive or None")
        if self.cleanup_retention <= timedelta(0):
            raise ValueError("cleanup_retention must be positive")
        if (
            isinstance(self.cleanup_batch_size, bool)
            or not 1 <= self.cleanup_batch_size <= 10_000
        ):
            raise ValueError("cleanup_batch_size must be between 1 and 10000")
        if not self.cookie_path.startswith("/") or self.cookie_path.endswith("/"):
            raise ValueError(
                "cookie_path must be an absolute path without a trailing slash"
            )
        if not self.secure and not self.allow_insecure_dev:
            raise ValueError("Insecure refresh cookies require allow_insecure_dev=True")
        if self.same_site not in {"strict", "lax"}:
            raise ValueError("same_site must be 'strict' or 'lax'")
        normalized_allowed_origins = tuple(
            dict.fromkeys(map(_normalize_browser_origin, self.allowed_origins))
        )
        if self.secure and any(
            not origin.startswith("https://") for origin in normalized_allowed_origins
        ):
            raise ValueError("Secure browser session allowed_origins must use HTTPS")
        if not self.secure:
            for origin in normalized_allowed_origins:
                _require_local_http_origin(origin)
        object.__setattr__(
            self,
            "allowed_origins",
            normalized_allowed_origins,
        )
        if self.public_origin is not None:
            normalized_public_origin = _normalize_browser_origin(self.public_origin)
            if self.secure and not normalized_public_origin.startswith("https://"):
                raise ValueError(
                    "A secure browser session public_origin must use HTTPS"
                )
            if not self.secure:
                _require_local_http_origin(normalized_public_origin)
            object.__setattr__(self, "public_origin", normalized_public_origin)


def _browser_session_bool_env(
    source: Mapping[str, str],
    name: str,
) -> bool:
    raw = source.get(name)
    if raw is None:
        return False
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be an explicit boolean")


_PUBLIC_ORIGIN_HINT = (
    "set it to the exact origin browsers use to reach this install, "
    "scheme and host without a path, e.g. https://app.example.com"
)


def browser_session_config_from_env(
    *,
    default_public_origin: str | None = None,
    environ: Mapping[str, str] | None = None,
    **config: Any,
) -> BrowserSessionConfig:
    """Build the browser-session contract from the shared environment.

    Secure HTTPS cookies remain the default. Plain HTTP is accepted only when
    ``BROWSER_SESSION_ALLOW_INSECURE=1`` accompanies an exact local/LAN
    ``BROWSER_SESSION_PUBLIC_ORIGIN``. Cookie security fields are owned by this
    loader so callers cannot accidentally override the environment contract.

    ``BROWSER_SESSION_ALLOWED_ORIGINS`` lists other addresses, comma-separated,
    that pass the origin check too (a second LAN address, say), each checked
    like the public origin; they join ``allowed_origins`` given in code. The
    public origin stays the one address for links, invites and single sign-on.

    The origin belongs to the deployment, not the code: without
    ``default_public_origin`` the environment must name it, and a missing
    value fails at startup instead of silently serving someone else's host.
    """

    reserved = {"public_origin", "secure", "allow_insecure_dev"} & config.keys()
    if reserved:
        names = ", ".join(sorted(reserved))
        raise TypeError(f"browser session environment owns: {names}")

    source = os.environ if environ is None else environ
    public_origin = source.get(
        "BROWSER_SESSION_PUBLIC_ORIGIN",
        default_public_origin,
    )
    if public_origin is None or not public_origin.strip():
        raise ValueError(
            f"BROWSER_SESSION_PUBLIC_ORIGIN is required: {_PUBLIC_ORIGIN_HINT}"
        )
    if "," in public_origin:
        raise ValueError(
            "BROWSER_SESSION_PUBLIC_ORIGIN takes one address; put the others "
            "in BROWSER_SESSION_ALLOWED_ORIGINS"
        )
    if public_origin != public_origin.strip():
        raise ValueError(
            "BROWSER_SESSION_PUBLIC_ORIGIN must not have leading or trailing "
            f"whitespace: {_PUBLIC_ORIGIN_HINT}"
        )
    try:
        normalized_origin = _normalize_browser_origin(public_origin)
    except ValueError as exc:
        raise ValueError(
            f"BROWSER_SESSION_PUBLIC_ORIGIN is invalid ({exc}): {_PUBLIC_ORIGIN_HINT}"
        ) from exc
    allow_insecure = _browser_session_bool_env(
        source,
        "BROWSER_SESSION_ALLOW_INSECURE",
    )
    parsed = urlsplit(normalized_origin)

    if allow_insecure:
        if "BROWSER_SESSION_PUBLIC_ORIGIN" not in source:
            raise ValueError(
                "BROWSER_SESSION_ALLOW_INSECURE requires an explicit "
                "BROWSER_SESSION_PUBLIC_ORIGIN"
            )
        if parsed.scheme != "http":
            raise ValueError(
                "BROWSER_SESSION_ALLOW_INSECURE requires an exact local/LAN "
                "http BROWSER_SESSION_PUBLIC_ORIGIN"
            )
    elif parsed.scheme != "https":
        raise ValueError(
            "HTTP browser sessions require BROWSER_SESSION_ALLOW_INSECURE=1"
        )

    extra_origins = _browser_session_allowed_origins_env(
        source,
        allow_insecure=allow_insecure,
    )
    code_origins = tuple(config.pop("allowed_origins", ()))
    return BrowserSessionConfig(
        public_origin=normalized_origin,
        secure=not allow_insecure,
        allow_insecure_dev=allow_insecure,
        allowed_origins=code_origins + extra_origins,
        **config,
    )


def _browser_session_allowed_origins_env(
    source: Mapping[str, str],
    *,
    allow_insecure: bool,
) -> tuple[str, ...]:
    """``BROWSER_SESSION_ALLOWED_ORIGINS``: other addresses that may sign in.

    Comma-separated, spaces around the commas ignored, empty means none. Each
    is checked like the public origin: HTTPS, or with
    ``BROWSER_SESSION_ALLOW_INSECURE=1`` also exact local/LAN HTTP.
    """

    name = "BROWSER_SESSION_ALLOWED_ORIGINS"
    raw = source.get(name, "")
    origins: list[str] = []
    for entry in (part.strip() for part in raw.split(",")):
        if not entry:
            continue
        try:
            origin = _normalize_browser_origin(entry)
        except ValueError as exc:
            raise ValueError(
                f"{name} has an invalid origin ({exc}): list exact origins, "
                "scheme and host without a path, separated by commas, e.g. "
                "https://app.example.com,https://family.example.org"
            ) from exc
        if origin.startswith("http://"):
            if not allow_insecure:
                raise ValueError(
                    f"{name} has an http origin ({origin!r}): HTTP browser "
                    "sessions require BROWSER_SESSION_ALLOW_INSECURE=1 and an "
                    "http BROWSER_SESSION_PUBLIC_ORIGIN"
                )
            try:
                _require_local_http_origin(origin)
            except ValueError as exc:
                raise ValueError(f"{name} has {origin!r}: {exc}") from exc
        origins.append(origin)
    return tuple(origins)


async def cleanup_browser_sessions(
    session_model: type,
    db: AsyncSession,
    *,
    retention: timedelta,
    batch_size: int,
    now: datetime | None = None,
) -> int:
    """Delete one bounded batch of expired or long-revoked session families.

    Applications should index ``expires_at`` and ``revoked_at`` as provided by
    the browser-session model mixins. Candidate IDs are selected through those
    two indexes independently, then deleted in one bounded statement.
    """

    if retention <= timedelta(0):
        raise ValueError("retention must be positive")
    if isinstance(batch_size, bool) or not 1 <= batch_size <= 10_000:
        raise ValueError("batch_size must be between 1 and 10000")
    resolved_now = now or datetime.now(timezone.utc)
    if resolved_now.tzinfo is None or resolved_now.utcoffset() is None:
        raise ValueError("now must include a timezone")
    cutoff = resolved_now.astimezone(timezone.utc) - retention

    expired_ids = list(
        (
            await db.execute(
                select(session_model.id)
                .where(session_model.expires_at <= cutoff)
                .order_by(session_model.expires_at, session_model.id)
                .limit(batch_size)
            )
        )
        .scalars()
        .all()
    )
    candidate_ids = expired_ids
    remaining = batch_size - len(candidate_ids)
    if remaining:
        revoked_query = (
            select(session_model.id)
            .where(
                session_model.revoked_at.is_not(None),
                session_model.revoked_at <= cutoff,
            )
            .order_by(session_model.revoked_at, session_model.id)
            .limit(remaining)
        )
        if candidate_ids:
            revoked_query = revoked_query.where(session_model.id.not_in(candidate_ids))
        candidate_ids.extend(list((await db.execute(revoked_query)).scalars().all()))

    if candidate_ids:
        await db.execute(
            delete(session_model)
            .where(session_model.id.in_(candidate_ids))
            .execution_options(synchronize_session=False)
        )
    return len(candidate_ids)


__all__ = [
    "BrowserSessionConfig",
    "_normalize_browser_origin",
    "browser_session_config_from_env",
    "cleanup_browser_sessions",
]
