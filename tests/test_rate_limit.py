from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException, Request

from inator_backend_kit.rate_limit import (
    SlidingWindowRateLimiter,
    ipv6_prefix_client_key,
    request_client_host,
)


def _request(host: str = "203.0.113.10") -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": "/auth/login",
            "raw_path": b"/auth/login",
            "query_string": b"",
            "headers": [],
            "client": (host, 12345),
            "server": ("test", 443),
        }
    )


def test_sliding_window_limiter_sets_retry_after() -> None:
    now = [1_000.0]
    limiter = SlidingWindowRateLimiter(
        limit=2,
        window_seconds=10,
        clock=lambda: now[0],
        detail="Slow down",
    )

    limiter.check(_request())
    limiter.check(_request())
    now[0] += 4.2

    with pytest.raises(HTTPException) as exc_info:
        limiter.check(_request())

    assert exc_info.value.status_code == 429
    assert exc_info.value.detail == "Slow down"
    assert exc_info.value.headers == {"Retry-After": "6"}

    now[0] += 5.9
    limiter.check(_request())


def test_sliding_window_limiter_bounds_and_prunes_keys() -> None:
    now = [1_000.0]
    limiter = SlidingWindowRateLimiter(
        limit=1,
        window_seconds=10,
        max_keys=2,
        clock=lambda: now[0],
    )

    limiter.check(_request("203.0.113.1"))
    limiter.check(_request("203.0.113.2"))
    limiter.check(_request("203.0.113.3"))
    assert len(limiter._buckets) == 2

    now[0] += 11
    limiter.check(_request("203.0.113.4"))
    assert list(limiter._buckets) == ["203.0.113.4"]


def test_a_full_limiter_evicts_the_least_recently_accepted_client() -> None:
    now = [1_000.0]
    limiter = SlidingWindowRateLimiter(
        limit=2,
        window_seconds=60,
        max_keys=2,
        clock=lambda: now[0],
    )

    def tick() -> None:
        now[0] += 1

    limiter.check(_request("203.0.113.1"))  # A
    tick()
    limiter.check(_request("203.0.113.2"))  # B: one request left
    tick()
    limiter.check(_request("203.0.113.1"))  # A is used again, now spent
    tick()
    limiter.check(_request("203.0.113.3"))  # C pushes B out, not A
    tick()

    with pytest.raises(HTTPException) as refused:
        limiter.check(_request("203.0.113.1"))
    assert refused.value.status_code == 429
    tick()
    # B starts over with a full budget, so it was forgotten. A refused
    # request does not count as use: A is now the oldest and makes room.
    limiter.check(_request("203.0.113.2"))
    tick()
    limiter.check(_request("203.0.113.2"))
    tick()
    with pytest.raises(HTTPException):
        limiter.check(_request("203.0.113.2"))


def test_an_idle_client_frees_its_slot_when_its_window_ends() -> None:
    now = [1_000.0]
    limiter = SlidingWindowRateLimiter(
        limit=1,
        window_seconds=10,
        max_keys=2,
        clock=lambda: now[0],
    )

    limiter.check(_request("203.0.113.1"))
    now[0] += 5
    limiter.check(_request("203.0.113.2"))
    now[0] += 6  # A's window is over, B's is not
    limiter.check(_request("203.0.113.3"))

    # C took A's freed slot instead of evicting B, so B is still limited.
    with pytest.raises(HTTPException):
        limiter.check(_request("203.0.113.2"))


def test_sliding_window_limiter_is_thread_safe() -> None:
    limiter = SlidingWindowRateLimiter(limit=10)

    def attempt() -> bool:
        try:
            limiter.check(_request())
        except HTTPException as exc:
            assert exc.status_code == 429
            return False
        return True

    with ThreadPoolExecutor(max_workers=20) as executor:
        outcomes = list(executor.map(lambda _: attempt(), range(20)))

    assert outcomes.count(True) == 10
    assert outcomes.count(False) == 10


def test_limiter_validates_bounds_and_uses_asgi_client() -> None:
    assert request_client_host(_request("198.51.100.7")) == "198.51.100.7"
    with pytest.raises(ValueError, match="positive"):
        SlidingWindowRateLimiter(limit=0)
    with pytest.raises(ValueError, match="window"):
        SlidingWindowRateLimiter(limit=1, window_seconds=0)
    with pytest.raises(ValueError, match="key cap"):
        SlidingWindowRateLimiter(limit=1, max_keys=0)


def test_limiter_accepts_an_explicit_client_key_contract() -> None:
    limiter = SlidingWindowRateLimiter(
        limit=1,
        key_resolver=lambda _request: "trusted-proxy-client",
    )

    limiter.check(_request("203.0.113.1"))
    with pytest.raises(HTTPException):
        limiter.check(_request("203.0.113.2"))


def _accepted(limiter: SlidingWindowRateLimiter, *hosts: str) -> list[bool]:
    answers = []
    for host in hosts:
        try:
            limiter.check(_request(host))
            answers.append(True)
        except HTTPException:
            answers.append(False)
    return answers


def test_one_ipv6_network_is_one_client_when_asked() -> None:
    limiter = SlidingWindowRateLimiter(limit=1, key_resolver=ipv6_prefix_client_key())

    assert _accepted(
        limiter,
        "2001:db8:1:2::1",
        "2001:db8:1:2:ffff::9",  # the same /64
        "2001:db8:1:3::1",  # the next one
    ) == [True, False, True]


def test_ipv4_clients_stay_apart_in_every_spelling() -> None:
    limiter = SlidingWindowRateLimiter(limit=1, key_resolver=ipv6_prefix_client_key())

    assert _accepted(
        limiter,
        "203.0.113.1",
        "203.0.113.2",
        # A dual-stack socket's spelling: 2 is known, 3 is new.
        "::ffff:203.0.113.2",
        "::ffff:203.0.113.3",
        # Through NAT64.
        "64:ff9b::cb00:7104",
        "64:ff9b::cb00:7105",
    ) == [True, True, False, True, True, True]


def test_an_address_that_is_none_is_its_own_client() -> None:
    limiter = SlidingWindowRateLimiter(limit=1, key_resolver=ipv6_prefix_client_key())

    assert _accepted(limiter, "testclient", "fe80::1%eth0", "fe80::2%eth0") == [
        True,
        True,
        False,
    ]


@pytest.mark.parametrize("length", [0, 129, True, "64"])
def test_a_prefix_that_is_no_prefix_is_refused(length: object) -> None:
    with pytest.raises(ValueError, match="prefix"):
        ipv6_prefix_client_key(length)  # type: ignore[arg-type]
