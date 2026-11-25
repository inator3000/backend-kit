"""Push subscriptions: what a browser hands over, which ones the kit accepts,
and the store port each application implements.

An endpoint is a capability URL at a push service. The backend POSTs to it,
so an endpoint a user typed in would make the backend dial anything; only
HTTPS endpoints at the known push services pass (:data:`PUSH_SERVICE_HOSTS`).
Endpoints are logged and reported by host only: the path is the capability.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, runtime_checkable
from uuid import UUID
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
# A device's name: what the browser makes of itself ("Chrome · Android") or
# what the user renamed it to.
MAX_DEVICE_NAME_LENGTH = 64


def host_matches(host: str, suffixes: Iterable[str]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in suffixes)


def endpoint_host(endpoint: str) -> str:
    return (urlsplit(endpoint).hostname or "?").lower()


def endpoint_digest(endpoint: str) -> str:
    """SHA-256 of ``endpoint`` (hex): how a store finds an endpoint, and how a
    page tells its own device in a list without the endpoint being sent."""

    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()


def clean_device_name(name: str) -> str | None:
    """``name`` with its runs of spaces made one and its ends trimmed, or
    ``None`` when nothing is left. Raises ``ValueError`` for a control
    character or a name longer than :data:`MAX_DEVICE_NAME_LENGTH`."""

    if any(ord(char) < 0x20 or 0x7F <= ord(char) < 0xA0 for char in name):
        raise ValueError("a device name is one line of text")
    cleaned = " ".join(name.split())
    if len(cleaned) > MAX_DEVICE_NAME_LENGTH:
        raise ValueError(f"a device name is at most {MAX_DEVICE_NAME_LENGTH} characters")
    return cleaned or None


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


@dataclass(frozen=True)
class PushDevice:
    """One of a user's subscriptions as the device list shows it.

    ``endpoint_sha256`` lets a page find its own row (it hashes the endpoint
    it holds); the endpoint itself, a capability, is not shown.
    """

    id: UUID
    name: str | None
    created_at: datetime
    last_sent_at: datetime | None
    endpoint: str = field(repr=False)

    @property
    def endpoint_sha256(self) -> str:
        return endpoint_digest(self.endpoint)


@runtime_checkable
class PushDeviceStore[UserIdT](PushSubscriptionStore[UserIdT], Protocol):
    """A :class:`PushSubscriptionStore` that also keeps each subscription as a
    device: its name, when it was added and last sent to, and the removals
    made from another device. The push router mounts the device routes for a
    store of this kind.
    """

    async def save_device(
        self,
        user_id: UserIdT,
        subscription: PushSubscriptionInfo,
        *,
        name: str | None,
        resume: bool,
    ) -> bool:
        """``save`` with the name the browser gives itself, kept only while
        the device has none (a rename stays). With ``resume`` (the page
        re-sending the subscription it holds) a device the user removed is
        not brought back: the removal is forgotten and ``False`` returned,
        so the page drops its subscription. Without it the device is back."""
        ...

    async def devices(self, user_id: UserIdT) -> Sequence[PushDevice]: ...

    async def rename_device(self, user_id: UserIdT, device_id: UUID, name: str) -> PushDevice | None:
        """``None`` when ``device_id`` is not one of ``user_id``'s devices."""
        ...

    async def remove_device(self, user_id: UserIdT, device_id: UUID) -> bool:
        """Stop sending to the device whether or not it is online, and keep
        only the endpoint's digest so its page's next ``resume`` is refused;
        ``False`` when it is not ``user_id``'s."""
        ...

    async def mark_sent(self, endpoints: Sequence[str], at: datetime) -> None:
        """Record that the push service took a notification for each endpoint."""
        ...


__all__ = [
    "MAX_DEVICE_NAME_LENGTH",
    "MAX_ENDPOINT_LENGTH",
    "PUSH_SERVICE_HOSTS",
    "SILENT_PUSH_INTOLERANT_HOSTS",
    "PushDevice",
    "PushDeviceStore",
    "PushSubscriptionInfo",
    "PushSubscriptionStore",
    "clean_device_name",
    "endpoint_digest",
    "endpoint_host",
    "endpoint_problem",
]
