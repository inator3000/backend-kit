"""Send, replace and withdraw a user's notifications over Web Push.

Every message is a small JSON envelope the UI kit's service worker
understands (``v`` is its version):

- ``{"v": 1, "type": "show", "title", "body", "tag", ...}`` shows a
  notification; one with the ``tag`` of a visible notification replaces it;
- ``{"v": 1, "type": "withdraw", "tag"}`` closes the visible notifications
  with that tag.

A tagged message also carries a ``Topic`` header derived from the tag, so the
push service keeps only the newest of them while the device is offline: a
withdraw that overtakes an undelivered "coffee is ready" replaces it there.

Payloads are encrypted per subscription (RFC 8291, ``aes128gcm``) and signed
with the installation's VAPID key (RFC 8292). A subscription the push service
reports gone (404, 410) is pruned from the store. Logs name the push service
host and the status, never the endpoint path, the keys or the token.

Platform limits the sender cannot lift (README "Web Push"): Safari, macOS and
iOS alike, revokes the permission of a site whose push shows nothing, so a
withdraw is not sent to Apple endpoints by default (outcome ``skipped``); a
replacement with the same tag works there. Chrome tolerates an occasional push
that leaves no notification visible and otherwise shows its own "site updated
in the background" notice.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import time
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

import http_ece
import httpx
from cryptography.hazmat.primitives.asymmetric import ec

from .subscriptions import (
    PUSH_SERVICE_HOSTS,
    SILENT_PUSH_INTOLERANT_HOSTS,
    PushSubscriptionInfo,
    PushSubscriptionStore,
    endpoint_host,
    endpoint_problem,
    host_matches,
)
from .vapid import VapidConfig, b64url_decode, b64url_encode

logger = logging.getLogger("inator_backend_kit.push")


# Set while a PushSender posts, whatever host it dials (allowed_hosts= may
# widen the list) and whatever client it was given.
_POSTING_PUSH: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "inator_backend_kit_push_posting", default=False
)


class _RedactPushEndpoints(logging.Filter):
    """httpx logs every request's full URL at INFO; for a push endpoint that is
    the capability itself. Its records about a push request keep the host."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if (
            _POSTING_PUSH.get()
            and isinstance(args, tuple)
            and len(args) > 1
            and isinstance(args[1], httpx.URL)
        ):
            url = args[1]
            record.args = (args[0], f"{url.scheme}://{url.host}/…", *args[2:])
        return True


if not any(isinstance(item, _RedactPushEndpoints) for item in logging.getLogger("httpx").filters):
    logging.getLogger("httpx").addFilter(_RedactPushEndpoints())

PUSH_PAYLOAD_VERSION = 1
# One aes128gcm record of 4096 bytes: 86 header bytes, a 16-byte tag and the
# padding delimiter leave 3993 bytes of plaintext.
MAX_PAYLOAD_BYTES = 3993
MAX_TTL_SECONDS = 28 * 24 * 60 * 60
DEFAULT_TTL_SECONDS = 60 * 60
DEFAULT_WITHDRAW_TTL_SECONDS = 24 * 60 * 60
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_CONCURRENCY = 8
MAX_TAG_LENGTH = 128

type Urgency = Literal["very-low", "low", "normal", "high"]
URGENCIES: frozenset[str] = frozenset({"very-low", "low", "normal", "high"})


class PushPayloadTooLarge(ValueError):
    """The message does not fit one push record (:data:`MAX_PAYLOAD_BYTES`)."""


class PushOutcome(StrEnum):
    DELIVERED = "delivered"
    """The push service accepted the message."""
    GONE = "gone"
    """The subscription no longer exists; it was pruned from the store."""
    FAILED = "failed"
    """Not accepted this time (network, 429, 5xx, a refused token); kept."""
    REFUSED = "refused"
    """The stored endpoint is not at an allowed push service; not dialled."""
    SKIPPED = "skipped"
    """Deliberately not sent (a withdraw to a Safari subscription)."""


@dataclass(frozen=True)
class PushResult:
    host: str
    outcome: PushOutcome
    status: int | None = None
    retry_after: str | None = None


@dataclass(frozen=True)
class PushReport:
    results: tuple[PushResult, ...] = ()

    def count(self, outcome: PushOutcome) -> int:
        return sum(1 for result in self.results if result.outcome is outcome)

    @property
    def delivered(self) -> int:
        return self.count(PushOutcome.DELIVERED)

    @property
    def pruned(self) -> int:
        return self.count(PushOutcome.GONE)

    @property
    def failed(self) -> int:
        return self.count(PushOutcome.FAILED)


def _topic(tag: str) -> str:
    # RFC 8030 Topic: at most 32 characters of the base64url alphabet.
    return b64url_encode(hashlib.sha256(tag.encode("utf-8")).digest())[:32]


def _check_tag(tag: str | None, *, required: bool) -> str | None:
    if tag is None:
        if required:
            raise ValueError("a tag is required")
        return None
    if not isinstance(tag, str) or not tag.strip() or len(tag) > MAX_TAG_LENGTH:
        raise ValueError(f"a tag must be a non-blank string of at most {MAX_TAG_LENGTH} characters")
    return tag


def _check_url(url: str | None) -> str | None:
    # The service worker opens it on click: a path on the application's own
    # origin, never another site.
    if url is None:
        return None
    # A URL parser drops tab, CR and LF, so "/\t/evil.example" would read as
    # "//evil.example": no control character or space at all.
    if any(ord(char) <= 0x20 or ord(char) == 0x7F for char in url):
        raise ValueError("url must not contain spaces or control characters")
    if not url.startswith("/") or url.startswith("//") or "\\" in url:
        raise ValueError("url must be a path on the application's origin, such as /coffee")
    return url


def _check_ttl(ttl: int) -> int:
    if not isinstance(ttl, int) or isinstance(ttl, bool) or not 0 <= ttl <= MAX_TTL_SECONDS:
        raise ValueError(f"ttl must be whole seconds between 0 and {MAX_TTL_SECONDS}")
    return ttl


def _check_urgency(urgency: str) -> str:
    if urgency not in URGENCIES:
        raise ValueError(f"urgency must be one of {', '.join(sorted(URGENCIES))}")
    return urgency


def encode_payload(message: Mapping[str, Any]) -> bytes:
    """``message`` as the UTF-8 JSON a push carries; too large raises."""

    payload = json.dumps(
        {key: value for key, value in message.items() if value is not None},
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise PushPayloadTooLarge(
            f"the push message is {len(payload)} bytes; at most {MAX_PAYLOAD_BYTES} fit"
        )
    return payload


def encrypt_payload(payload: bytes, subscription: PushSubscriptionInfo) -> bytes:
    """RFC 8291 ``aes128gcm`` body of ``payload`` for one subscription."""

    return http_ece.encrypt(
        payload,
        private_key=ec.generate_private_key(ec.SECP256R1()),
        dh=b64url_decode(subscription.p256dh),
        auth_secret=b64url_decode(subscription.auth),
        version="aes128gcm",
    )


class PushSender[UserIdT]:
    """Delivers messages to every subscription a user has in ``store``.

    ``client`` defaults to an ``httpx.AsyncClient`` the sender owns (close it
    with :meth:`aclose` or ``async with``); it never follows redirects.
    ``allowed_hosts`` are the push service host suffixes it dials.
    ``withdraw_to_silent_intolerant`` sends withdraws to Safari too; off by
    default because Safari revokes the permission of a site whose push shows
    nothing.
    """

    def __init__(
        self,
        vapid: VapidConfig,
        store: PushSubscriptionStore[UserIdT],
        *,
        client: httpx.AsyncClient | None = None,
        allowed_hosts: Iterable[str] = PUSH_SERVICE_HOSTS,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        concurrency: int = DEFAULT_CONCURRENCY,
        withdraw_to_silent_intolerant: bool = False,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        self._vapid = vapid
        self._store = store
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=timeout_seconds, follow_redirects=False
        )
        self._allowed_hosts = tuple(allowed_hosts)
        self._concurrency = concurrency
        self._withdraw_to_silent_intolerant = withdraw_to_silent_intolerant

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> PushSender[UserIdT]:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def send(
        self,
        user_id: UserIdT,
        title: str,
        body: str = "",
        *,
        tag: str | None = None,
        data: Mapping[str, Any] | None = None,
        ttl: int = DEFAULT_TTL_SECONDS,
        urgency: Urgency = "normal",
        url: str | None = None,
        icon: str | None = None,
        badge: str | None = None,
        renotify: bool | None = None,
        require_interaction: bool = False,
        silent: bool = False,
        endpoint: str | None = None,
    ) -> PushReport:
        """Show a notification on each of the user's devices.

        With a ``tag`` it replaces a visible notification of that tag and
        alerts again (``renotify`` defaults to true for a tagged message).
        ``endpoint`` sends to that one of the user's subscriptions only; an
        endpoint the user does not have gets nothing (an empty report).
        """

        tag = _check_tag(tag, required=False)
        if renotify is None:
            renotify = tag is not None
        if renotify and tag is None:
            raise ValueError("renotify needs a tag")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("a notification needs a title")
        payload = encode_payload(
            {
                "v": PUSH_PAYLOAD_VERSION,
                "type": "show",
                "title": title,
                "body": body,
                "tag": tag,
                "data": dict(data) if data is not None else None,
                "url": _check_url(url),
                "icon": icon,
                "badge": badge,
                "renotify": renotify or None,
                "requireInteraction": require_interaction or None,
                "silent": silent or None,
                "timestamp": int(time.time() * 1000),
            }
        )
        return await self._deliver(
            user_id,
            payload,
            ttl=_check_ttl(ttl),
            urgency=_check_urgency(urgency),
            tag=tag,
            withdraw=False,
            endpoint=endpoint,
        )

    async def replace(
        self,
        user_id: UserIdT,
        tag: str,
        title: str,
        body: str = "",
        **options: Any,
    ) -> PushReport:
        """Replace the notification with ``tag`` without alerting again."""

        options.setdefault("renotify", False)
        return await self.send(
            user_id, title, body, tag=_check_tag(tag, required=True), **options
        )

    async def withdraw(
        self,
        user_id: UserIdT,
        tag: str,
        *,
        ttl: int = DEFAULT_WITHDRAW_TTL_SECONDS,
        urgency: Urgency = "normal",
    ) -> PushReport:
        """Close the user's notifications with ``tag`` where the platform allows."""

        tag = _check_tag(tag, required=True)
        payload = encode_payload({"v": PUSH_PAYLOAD_VERSION, "type": "withdraw", "tag": tag})
        return await self._deliver(
            user_id,
            payload,
            ttl=_check_ttl(ttl),
            urgency=_check_urgency(urgency),
            tag=tag,
            withdraw=True,
        )

    async def _deliver(
        self,
        user_id: UserIdT,
        payload: bytes,
        *,
        ttl: int,
        urgency: str,
        tag: str | None,
        withdraw: bool,
        endpoint: str | None = None,
    ) -> PushReport:
        subscriptions = list(await self._store.for_user(user_id))
        if endpoint is not None:
            subscriptions = [item for item in subscriptions if item.endpoint == endpoint]
        gate = asyncio.Semaphore(self._concurrency)

        async def one(subscription: PushSubscriptionInfo) -> PushResult:
            async with gate:
                try:
                    return await self._post(
                        subscription, payload, ttl=ttl, urgency=urgency, tag=tag, withdraw=withdraw
                    )
                except Exception as error:
                    # One device's failure (a store error while pruning, an
                    # encryption error) must not cost the others their report:
                    # a caller that retried on an exception would send the
                    # message again to the devices that did get it.
                    host = endpoint_host(subscription.endpoint)
                    logger.warning("push: sending to %s failed (%s)", host, type(error).__name__)
                    return PushResult(host, PushOutcome.FAILED)

        results = await asyncio.gather(*(one(item) for item in subscriptions))
        if not withdraw:
            await self._mark_sent(
                [
                    subscription.endpoint
                    for subscription, result in zip(subscriptions, results, strict=True)
                    if result.outcome is PushOutcome.DELIVERED
                ]
            )
        return PushReport(tuple(results))

    async def _mark_sent(self, endpoints: list[str]) -> None:
        # A device list's "last sent"; a store without one has nothing to do.
        mark_sent = getattr(self._store, "mark_sent", None)
        if mark_sent is None or not endpoints:
            return
        try:
            await mark_sent(endpoints, datetime.now(UTC))
        except Exception as error:
            # The messages went out; a caller that retried on an exception
            # would send them again.
            logger.warning("push: recording the send failed (%s)", type(error).__name__)

    async def _post(
        self,
        subscription: PushSubscriptionInfo,
        payload: bytes,
        *,
        ttl: int,
        urgency: str,
        tag: str | None,
        withdraw: bool,
    ) -> PushResult:
        host = endpoint_host(subscription.endpoint)
        if endpoint_problem(subscription.endpoint, self._allowed_hosts) is not None:
            logger.warning("push: not dialling %s, not an allowed push service", host)
            return PushResult(host, PushOutcome.REFUSED)
        if withdraw and not self._withdraw_to_silent_intolerant and host_matches(
            host, SILENT_PUSH_INTOLERANT_HOSTS
        ):
            return PushResult(host, PushOutcome.SKIPPED)
        if subscription.key_problem() is not None:
            await self._store.prune(subscription.endpoint)
            logger.info("push: pruned a subscription at %s with unusable keys", host)
            return PushResult(host, PushOutcome.GONE)

        headers = {
            "Authorization": self._vapid.authorization(subscription.endpoint),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(ttl),
            "Urgency": urgency,
        }
        if tag is not None:
            headers["Topic"] = _topic(tag)
        body = encrypt_payload(payload, subscription)
        posting = _POSTING_PUSH.set(True)
        try:
            # Per request, so it holds for a client the application passed in.
            response = await self._client.post(
                subscription.endpoint, content=body, headers=headers, follow_redirects=False
            )
        except httpx.HTTPError as error:
            logger.warning("push: %s unreachable (%s)", host, type(error).__name__)
            return PushResult(host, PushOutcome.FAILED)
        finally:
            _POSTING_PUSH.reset(posting)

        status = response.status_code
        if status in (404, 410):
            await self._store.prune(subscription.endpoint)
            logger.info("push: pruned a subscription %s reported gone (%s)", host, status)
            return PushResult(host, PushOutcome.GONE, status)
        if 200 <= status < 300:
            return PushResult(host, PushOutcome.DELIVERED, status)
        retry_after = response.headers.get("Retry-After")
        logger.warning(
            "push: %s refused the message with %s%s",
            host,
            status,
            " (is the VAPID key the one the browser subscribed with?)" if status in (401, 403) else "",
        )
        return PushResult(host, PushOutcome.FAILED, status, retry_after)


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "DEFAULT_WITHDRAW_TTL_SECONDS",
    "MAX_PAYLOAD_BYTES",
    "PUSH_PAYLOAD_VERSION",
    "PushOutcome",
    "PushPayloadTooLarge",
    "PushReport",
    "PushResult",
    "PushSender",
    "Urgency",
    "encode_payload",
    "encrypt_payload",
]
