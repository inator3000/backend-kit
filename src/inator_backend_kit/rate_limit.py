"""Small bounded request rate-limiting primitives."""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Callable
from ipaddress import IPv6Address, IPv6Network, ip_address
from math import ceil
from threading import Lock
from time import monotonic

from fastapi import HTTPException, Request

from .dependency_error_responses import (
    DependencyErrorResponse,
    declare_dependency_error_responses,
)


ClientKeyResolver = Callable[[Request], str]


def request_client_host(request: Request) -> str:
    """Return the ASGI-resolved peer address used by the default limiter.

    Deployments behind a proxy must configure their ASGI server's trusted
    proxy handling so ``request.client`` represents the real peer. The kit
    deliberately does not trust forwarded headers on its own.
    """

    client = request.client
    return client.host if client is not None else "<unknown>"


# NAT64 (RFC 6052): IPv4 clients of an IPv6-only server share this one /96.
_NAT64 = IPv6Network("64:ff9b::/96")


def ipv6_prefix_client_key(prefix_length: int = 64) -> ClientKeyResolver:
    """A client key that counts an IPv6 network of ``prefix_length`` as one.

    A subscriber gets at least a whole /64, so with full addresses as keys
    (``request_client_host``, the default) one of them is unlimited clients.
    The cost: everyone in one /64, such as a household, shares a budget, as
    they do behind one IPv4 address. IPv4 clients stay apart, also when their
    address is written as an IPv6 one (``::ffff:203.0.113.5``, NAT64); a host
    that is no address is its own key.
    """

    if (
        isinstance(prefix_length, bool)
        or not isinstance(prefix_length, int)
        or not 1 <= prefix_length <= 128
    ):
        raise ValueError("the IPv6 prefix length must be an integer from 1 to 128")

    def client_key(request: Request) -> str:
        host = request_client_host(request)
        try:
            address = ip_address(host)
        except ValueError:
            return host
        if not isinstance(address, IPv6Address):
            return str(address)
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        if address in _NAT64:
            return str(address)
        # The zone (fe80::1%eth0) stays: link-local networks differ by it.
        network = IPv6Network((int(address), prefix_length), strict=False)
        zone = f"%{address.scope_id}" if address.scope_id else ""
        return f"{network}{zone}"

    return client_key


class SlidingWindowRateLimiter:
    """Thread-safe in-process limiter with bounded client-key storage.

    When the key table is full, a new key evicts the key whose last accepted
    request is the oldest; a refused request does not count as use.
    """

    def __init__(
        self,
        *,
        limit: int,
        window_seconds: float = 60.0,
        max_keys: int = 4096,
        key_resolver: ClientKeyResolver = request_client_host,
        detail: str = "Too many requests",
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if limit < 1:
            raise ValueError("rate limit must be positive")
        if window_seconds <= 0:
            raise ValueError("rate-limit window must be positive")
        if max_keys < 1:
            raise ValueError("rate-limit key cap must be positive")
        if not detail:
            raise ValueError("rate-limit detail must not be empty")
        self._limit = limit
        self._window_seconds = window_seconds
        self._max_keys = max_keys
        self._key_resolver = key_resolver
        self._detail = detail
        self._clock = clock
        # Ordered by each bucket's last accepted request, oldest first: an
        # accepted request moves its key to the end. With a non-decreasing
        # clock, expired keys and the eviction candidate are always at the
        # front, so pruning and eviction never walk the whole table.
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = Lock()
        # Calls to check(); no longer read here. Kept because application
        # tests read it (Movie's image-proxy test), so dropping it would make
        # a kit bump need an app edit.
        self._checks = 0

    @staticmethod
    def _prune_bucket(bucket: deque[float], cutoff: float) -> None:
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def _prune_keys(self, cutoff: float) -> None:
        """Drop keys whose newest request has left the window."""

        buckets = self._buckets
        while buckets:
            key, bucket = next(iter(buckets.items()))
            if bucket and bucket[-1] > cutoff:
                return
            del buckets[key]

    def check(self, request: Request) -> None:
        """Record one request or raise HTTP 429 with ``Retry-After``."""

        now = self._clock()
        cutoff = now - self._window_seconds
        key = self._key_resolver(request)

        with self._lock:
            self._checks += 1
            self._prune_keys(cutoff)

            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self._max_keys:
                    self._buckets.popitem(last=False)
                bucket = deque()
                self._buckets[key] = bucket
            else:
                self._prune_bucket(bucket, cutoff)

            if len(bucket) >= self._limit:
                retry_after = max(
                    1,
                    ceil(bucket[0] + self._window_seconds - now),
                )
                raise HTTPException(
                    429,
                    self._detail,
                    headers={"Retry-After": str(retry_after)},
                )
            bucket.append(now)
            self._buckets.move_to_end(key)

    def __call__(self, request: Request) -> None:
        """Allow the limiter to be used directly as a FastAPI dependency."""

        self.check(request)


RATE_LIMITED = DependencyErrorResponse(
    429,
    "Too many requests from this client; retry after the Retry-After delay",
    headers={"Retry-After": "Seconds until the next request can be accepted"},
)
# A limiter used as a dependency, ``Depends(limiter)`` or
# ``Depends(limiter.check)``; a handler that calls ``check`` itself declares
# RATE_LIMITED on the handler.
declare_dependency_error_responses(SlidingWindowRateLimiter, RATE_LIMITED)
declare_dependency_error_responses(SlidingWindowRateLimiter.check, RATE_LIMITED)
