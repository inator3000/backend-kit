"""The ntfy channel: one HTTPS POST per notification to the ntfy server the
operator configured, on a topic of the user's own.

The server comes from the deployment (``NTFY_URL``, optional ``NTFY_TOKEN``),
never from a user, so nothing user-typed is dialled. Each account's topic is
``<prefix>-<24 hex>``, an HMAC of its id under ``NTFY_TOPIC_SECRET``: stable,
not guessable from the id, and nothing to store. The user subscribes to it
in the ntfy app (Settings → Notifications shows it to them, and only them).
Changing the secret moves every topic; users subscribe again.

Needs ``httpx`` (the ``ntfy`` extra).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

NTFY_URL_ENV = "NTFY_URL"
NTFY_TOKEN_ENV = "NTFY_TOKEN"
NTFY_TOPIC_SECRET_ENV = "NTFY_TOPIC_SECRET"
MIN_SECRET_LENGTH = 32
MAX_MESSAGE_LENGTH = 4000
_PREFIX = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
_TOPIC_DIGITS = 24


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("must be the ntfy server's address, such as https://ntfy.sh")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("must not carry credentials, a query or a fragment")
    if parts.scheme == "http" and not _is_loopback(parts.hostname):
        raise ValueError("must use https (plain http only on this machine)")
    return url.rstrip("/")


@dataclass(frozen=True)
class NtfyConfig:
    """Where notifications are published and how a user's topic is named.

    ``public_origin`` (the application's own ``https://…``) makes a
    notification's link a click target in the ntfy app; without it the
    message has no link.
    """

    url: str
    topic_secret: str
    topic_prefix: str
    token: str | None = None
    public_origin: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "url", _check_url(self.url))
        if len(self.topic_secret) < MIN_SECRET_LENGTH:
            raise ValueError(f"the topic secret needs at least {MIN_SECRET_LENGTH} characters")
        if not _PREFIX.fullmatch(self.topic_prefix):
            raise ValueError("the topic prefix is 1 to 31 lower-case letters, digits or '-'")
        if self.public_origin is not None:
            object.__setattr__(self, "public_origin", self.public_origin.rstrip("/"))

    def topic(self, user_id: Any) -> str:
        digest = hmac.new(
            self.topic_secret.encode(), f"ntfy-topic:{user_id}".encode(), hashlib.sha256
        ).hexdigest()
        return f"{self.topic_prefix}-{digest[:_TOPIC_DIGITS]}"

    def subscribe_url(self, user_id: Any) -> str:
        return f"{self.url}/{self.topic(user_id)}"

    def __repr__(self) -> str:
        return f"NtfyConfig(url={self.url!r}, topic_prefix={self.topic_prefix!r})"


def ntfy_config_from_env(
    environ: Mapping[str, str] | None = None,
    *,
    topic_prefix: str,
    public_origin: str | None = None,
) -> NtfyConfig | None:
    """ntfy from ``NTFY_URL``, ``NTFY_TOPIC_SECRET`` and optional ``NTFY_TOKEN``.

    Neither of the first two set: ``None`` (ntfy is off). One without the
    other or a malformed value: ``RuntimeError`` naming the variable, at
    start-up; the message never contains the secret or the token.
    """

    source = os.environ if environ is None else environ
    url = source.get(NTFY_URL_ENV, "").strip()
    secret = source.get(NTFY_TOPIC_SECRET_ENV, "").strip()
    token = source.get(NTFY_TOKEN_ENV, "").strip() or None
    if not url and not secret:
        if token:
            raise RuntimeError(f"{NTFY_TOKEN_ENV} is set without {NTFY_URL_ENV}")
        return None
    if not url:
        raise RuntimeError(f"{NTFY_URL_ENV} is required when {NTFY_TOPIC_SECRET_ENV} is set")
    if not secret:
        raise RuntimeError(f"{NTFY_TOPIC_SECRET_ENV} is required when {NTFY_URL_ENV} is set")
    try:
        _check_url(url)
    except ValueError as error:
        raise RuntimeError(f"{NTFY_URL_ENV} {error}") from None
    if len(secret) < MIN_SECRET_LENGTH:
        raise RuntimeError(
            f"{NTFY_TOPIC_SECRET_ENV} needs at least {MIN_SECRET_LENGTH} characters "
            "(for example: openssl rand -hex 32)"
        )
    return NtfyConfig(
        url=url,
        topic_secret=secret,
        topic_prefix=topic_prefix,
        token=token,
        public_origin=public_origin,
    )


@dataclass(frozen=True)
class NtfyResult:
    """``sent``; ``retry`` (the server is down, busy or unreachable); or
    ``failed`` (it refused, which a retry will not change). ``error`` is a
    short reason that names no topic and no token."""

    status: Literal["sent", "retry", "failed"]
    error: str | None = None


class NtfySender:
    """Publishes to ntfy's JSON endpoint. Redirects are not followed; the
    host's proxy variables apply as for every other outbound call."""

    def __init__(self, config: NtfyConfig, *, client: Any = None, timeout: float = 10.0) -> None:
        self.config = config
        self._client = client
        self._timeout = timeout

    def _http(self) -> Any:
        if self._client is None:
            import httpx

            self._client = httpx.AsyncClient(timeout=self._timeout, follow_redirects=False)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def send(
        self,
        user_id: Any,
        title: str,
        body: str = "",
        *,
        url: str | None = None,
        **_options: Any,
    ) -> NtfyResult:
        import httpx

        message = (body.strip() or title.strip())[:MAX_MESSAGE_LENGTH]
        payload: dict[str, Any] = {"topic": self.config.topic(user_id), "title": title, "message": message}
        if url is not None and self.config.public_origin is not None:
            payload["click"] = f"{self.config.public_origin}{url}"
        headers = {"Authorization": f"Bearer {self.config.token}"} if self.config.token else {}
        try:
            answer = await self._http().post(f"{self.config.url}/", json=payload, headers=headers)
        except httpx.HTTPError:
            return NtfyResult("retry", "ntfy unreachable")
        if 200 <= answer.status_code < 300:
            return NtfyResult("sent")
        if answer.status_code == 429 or answer.status_code >= 500:
            return NtfyResult("retry", f"ntfy answered {answer.status_code}")
        return NtfyResult("failed", f"ntfy refused it ({answer.status_code})")


__all__ = [
    "NTFY_TOKEN_ENV",
    "NTFY_TOPIC_SECRET_ENV",
    "NTFY_URL_ENV",
    "NtfyConfig",
    "NtfyResult",
    "NtfySender",
    "ntfy_config_from_env",
]
