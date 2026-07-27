"""Small bounded request rate-limiting primitives."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from math import ceil
from threading import Lock
from time import monotonic

from fastapi import HTTPException, Request


ClientKeyResolver = Callable[[Request], str]


def request_client_host(request: Request) -> str:
    """Return the ASGI-resolved peer address used by the default limiter.

    Deployments behind a proxy must configure their ASGI server's trusted
    proxy handling so ``request.client`` represents the real peer. The kit
    deliberately does not trust forwarded headers on its own.
    """

    client = request.client
    return client.host if client is not None else "<unknown>"


class SlidingWindowRateLimiter:
    """Thread-safe in-process limiter with bounded client-key storage."""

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
        self._buckets: dict[str, deque[float]] = {}
        self._lock = Lock()
        self._checks = 0

    @staticmethod
    def _prune_bucket(bucket: deque[float], cutoff: float) -> None:
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def _prune_keys(self, cutoff: float) -> None:
        for key, bucket in tuple(self._buckets.items()):
            self._prune_bucket(bucket, cutoff)
            if not bucket:
                del self._buckets[key]

    def check(self, request: Request) -> None:
        """Record one request or raise HTTP 429 with ``Retry-After``."""

        now = self._clock()
        cutoff = now - self._window_seconds
        key = self._key_resolver(request)

        with self._lock:
            self._checks += 1
            if self._checks % 64 == 0 or key not in self._buckets:
                self._prune_keys(cutoff)

            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self._max_keys:
                    oldest_key = min(
                        self._buckets,
                        key=lambda candidate: self._buckets[candidate][-1],
                    )
                    del self._buckets[oldest_key]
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

    def __call__(self, request: Request) -> None:
        """Allow the limiter to be used directly as a FastAPI dependency."""

        self.check(request)
