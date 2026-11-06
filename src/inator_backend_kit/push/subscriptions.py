"""Push subscriptions: what a browser hands over, which ones the kit accepts,
and the store port each application implements.

An endpoint is a capability URL at a push service. The backend POSTs to it,
so an endpoint a user typed in would make the backend dial anything; only
HTTPS endpoints at the known push services pass (:data:`PUSH_SERVICE_HOSTS`).
Endpoints are logged and reported by host only: the path is the capability.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric import ec

from .vapid import b64url_decode

# Host suffixes of the push services browsers subscribe at. A subscription
# elsewhere is refused at subscribe time and skipped at send time.
PUSH_SERVICE_HOSTS: tuple[str, ...] = (
    "fcm.googleapis.com",  # Chrome, Edge on Android, Samsung Internet, Opera, Brave
    "android.googleapis.com",  # older Chrome subscriptions
    "push.services.mozilla.com",  # Firefox
    "notify.windows.com",  # Edge on Windows (WNS)
    "push.apple.com",  # Safari on macOS 13+, iOS/iPadOS 16.4+ home-screen apps
)
# Hosts whose browsers revoke the permission when a push shows nothing
# (WebKit: "Safari doesn't support invisible push notifications").
SILENT_PUSH_INTOLERANT_HOSTS: tuple[str, ...] = ("push.apple.com",)
MAX_ENDPOINT_LENGTH = 2048


def host_matches(host: str, suffixes: Iterable[str]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in suffixes)


def endpoint_host(endpoint: str) -> str:
    return (urlsplit(endpoint).hostname or "?").lower()


def endpoint_problem(endpoint: str, allowed_hosts: Iterable[str] = PUSH_SERVICE_HOSTS) -> str | None:
    """Why ``endpoint`` is not a push service URL the kit will dial, or ``None``."""

    if len(endpoint) > MAX_ENDPOINT_LENGTH:
        return "the endpoint is too long"
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        return "the endpoint is not a URL"
    if parts.scheme != "https" or not parts.hostname:
        return "the endpoint must be an https URL"
    if parts.username is not None or parts.password is not None:
        return "the endpoint must not carry credentials"
    if port not in (None, 443):
        return "the endpoint must use the default https port"
    if not host_matches(parts.hostname, allowed_hosts):
        return f"{parts.hostname.lower()} is not a known push service"
    return None


@dataclass(frozen=True)
class PushSubscriptionInfo:
    """One browser's subscription: endpoint and its two encryption keys.

    ``p256dh`` is the browser's P-256 public key (65 bytes uncompressed),
    ``auth`` its 16-byte auth secret, both base64url as
    ``PushSubscription.toJSON()`` gives them.
    """

    endpoint: str = field(repr=False)
    p256dh: str = field(repr=False)
    auth: str = field(repr=False)

    def __repr__(self) -> str:
        return f"PushSubscriptionInfo(host={endpoint_host(self.endpoint)!r})"

    def key_problem(self) -> str | None:
        """Why the keys cannot encrypt a message, or ``None``."""

        try:
            receiver = b64url_decode(self.p256dh)
            secret = b64url_decode(self.auth)
        except ValueError:
            return "the subscription keys must be base64url"
        if len(receiver) != 65 or receiver[0] != 0x04:
            return "keys.p256dh must be an uncompressed P-256 public key"
        try:
            ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), receiver)
        except ValueError:
            return "keys.p256dh is not a point on P-256"
        if len(secret) != 16:
            return "keys.auth must be 16 bytes"
        return None


class PushSubscriptionStore[UserIdT](Protocol):
    """Where an application keeps its users' subscriptions.

    Each method is its own transaction. An endpoint belongs to at most one user:
    ``save`` of an endpoint another user had moves it (the browser now signs in
    as someone else). :class:`~inator_backend_kit.push.models.SqlAlchemyPushSubscriptionStore`
    is the reference implementation.
    """

    async def save(self, user_id: UserIdT, subscription: PushSubscriptionInfo) -> None: ...

    async def remove(self, user_id: UserIdT, endpoint: str) -> bool:
        """Forget ``endpoint`` if it is ``user_id``'s; whether it was."""
        ...

    async def for_user(self, user_id: UserIdT) -> Sequence[PushSubscriptionInfo]: ...

    async def prune(self, endpoint: str) -> None:
        """Forget ``endpoint`` whoever owns it: the push service said it is gone."""
        ...


__all__ = [
    "MAX_ENDPOINT_LENGTH",
    "PUSH_SERVICE_HOSTS",
    "SILENT_PUSH_INTOLERANT_HOSTS",
    "PushSubscriptionInfo",
    "PushSubscriptionStore",
    "endpoint_host",
    "endpoint_problem",
]
