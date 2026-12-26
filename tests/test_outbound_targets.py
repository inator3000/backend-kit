"""The outbound-target policy refuses what a user must not make the backend dial."""

from __future__ import annotations

import asyncio
import ipaddress
import socket

import pytest

from inator_backend_kit import InvalidInputError, OutboundTargetPolicy
from inator_backend_kit.outbound_targets import (
    DEFAULT_NAT64_NETWORKS,
    connected_ipv4_networks,
    connected_ipv6_networks,
    connected_networks,
    parse_networks,
)

STRICT = OutboundTargetPolicy()
PROXY = OutboundTargetPolicy(schemes=frozenset({"http", "https", "socks5"}))


def _address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    return ipaddress.ip_address(text)


@pytest.mark.parametrize(
    ("address", "reason"),
    [
        ("127.0.0.1", "loopback"),
        ("127.8.9.10", "loopback"),
        ("::1", "loopback"),
        ("169.254.1.1", "link-local"),
        ("fe80::1", "link-local"),
        ("fe80::1%eth0", "link-local"),
        ("169.254.169.254", "metadata"),
        ("fd00:ec2::254", "metadata"),
        ("fd00:ec2::254%eth0", "metadata"),
        ("168.63.129.16", "metadata"),
        ("224.0.0.1", "multicast"),
        ("ff02::1", "multicast"),
        ("0.0.0.0", "unspecified"),
        ("::", "unspecified"),
        ("240.0.0.1", "reserved"),
        ("10.12.30.80", "private"),
        ("172.17.0.2", "private"),
        ("192.168.1.10", "private"),
        ("100.64.0.1", "private"),
        ("fd12:3456::1", "private"),
        ("192.0.2.1", "private"),
    ],
)
def test_the_strict_policy_refuses_every_non_public_address(address: str, reason: str) -> None:
    problem = STRICT.address_problem(_address(address))

    assert problem is not None
    assert reason in problem


@pytest.mark.parametrize("address", ["93.184.215.14", "8.8.8.8", "2606:4700:4700::1111"])
def test_public_addresses_pass(address: str) -> None:
    assert STRICT.address_problem(_address(address)) is None


@pytest.mark.parametrize(
    ("address", "reason"),
    [
        ("::ffff:127.0.0.1", "loopback"),
        ("::ffff:169.254.169.254", "metadata"),
        ("::ffff:0.0.0.0", "unspecified"),
        ("2002:7f00:1::", "loopback"),
        ("64:ff9b::7f00:1", "loopback"),
        ("64:ff9b::a9fe:a9fe", "metadata"),
    ],
)
def test_an_ipv6_wrapper_is_judged_by_the_ipv4_address_it_reaches(address: str, reason: str) -> None:
    problem = OutboundTargetPolicy(allow_private=True).address_problem(_address(address))

    assert problem is not None and reason in problem


def test_a_mapped_public_address_is_judged_as_that_public_address() -> None:
    assert STRICT.address_problem(_address("::ffff:8.8.8.8")) is None


def test_allow_private_opens_private_ranges_but_not_loopback_link_local_or_metadata() -> None:
    policy = OutboundTargetPolicy(allow_private=True)

    for address in ("10.12.30.80", "192.168.1.10", "100.64.0.1", "fd12:3456::1"):
        assert policy.address_problem(_address(address)) is None
    for address in ("127.0.0.1", "169.254.1.1", "100.100.100.200", "fd00:ec2::254", "0.0.0.0"):
        assert policy.address_problem(_address(address)) is not None


def test_allowed_networks_open_exactly_the_named_lan() -> None:
    policy = OutboundTargetPolicy(allowed_networks=parse_networks("10.12.60.0/24"))

    assert policy.address_problem(_address("10.12.60.7")) is None
    assert policy.address_problem(_address("10.12.30.80")) is not None
    assert policy.address_problem(_address("192.168.1.1")) is not None


def test_metadata_stays_refused_inside_an_allowed_network() -> None:
    policy = OutboundTargetPolicy(allowed_networks=parse_networks("169.254.0.0/16 100.64.0.0/10"))

    assert policy.address_problem(_address("169.254.10.10")) is None
    assert "metadata" in (policy.address_problem(_address("169.254.169.254")) or "")
    assert "metadata" in (policy.address_problem(_address("100.100.100.200")) or "")


def test_denied_networks_win_over_allowed_networks_and_allow_private() -> None:
    policy = OutboundTargetPolicy(
        allow_private=True,
        allowed_networks=parse_networks("172.16.0.0/12"),
        denied_networks=parse_networks("172.18.0.0/16"),
    )

    assert policy.address_problem(_address("172.17.0.2")) is None
    assert policy.host_problem("172.18.0.5") == "172.18.0.5 is an address in a denied network"


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "127.1", "0x7f000001", "2130706433", "017700000001", "[::1]", " 127.0.0.1 ", "127.0.0.1."],
)
def test_every_spelling_of_loopback_is_refused_without_dns(host: str) -> None:
    problem = STRICT.host_problem(host)

    assert problem is not None and "loopback" in problem


@pytest.mark.parametrize("host", ["localhost", "LOCALHOST.", "api.localhost", ""])
def test_loopback_names_and_empty_hosts_are_refused_without_dns(host: str) -> None:
    assert STRICT.host_problem(host) is not None


def test_a_name_passes_the_write_time_check_until_it_is_resolved() -> None:
    assert STRICT.host_problem("proxy.example.com") is None


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("ftp://proxy.example.com", "scheme"),
        ("proxy.example.com:8080", "scheme"),
        ("http:///path", "no host"),
        ("http://proxy.example.com:99999", "cannot be parsed"),
        ("http://proxy.example.com:0", "port 0"),
        ("http://evil.example\\@proxy.example.com/", "cannot be parsed"),
        ("http://user:pw@127.0.0.1:3128", "loopback"),
        ("socks5://10.0.0.1", "private"),
    ],
)
def test_url_problems_name_the_reason(url: str, reason: str) -> None:
    problem = PROXY.url_problem(url)

    assert problem is not None and reason in problem


def test_a_refused_url_never_repeats_its_credentials() -> None:
    problem = PROXY.url_problem("http://proxyuser:s3cret-pass@10.0.0.1:3128")

    assert problem is not None
    assert "s3cret-pass" not in problem and "proxyuser" not in problem


def test_the_port_allow_list_applies_to_explicit_and_default_ports() -> None:
    policy = OutboundTargetPolicy(ports=frozenset({443, 8443}))

    assert policy.url_problem("https://api.example.com") is None
    assert policy.url_problem("https://api.example.com:8443/x") is None
    assert "port 80" in (policy.url_problem("http://api.example.com") or "")
    assert "port 22" in (policy.url_problem("https://api.example.com:22") or "")


def test_a_scheme_without_a_default_port_needs_an_explicit_one() -> None:
    policy = OutboundTargetPolicy(schemes=frozenset({"imaps"}))

    assert "no default port" in (policy.url_problem("imaps://mail.example.com") or "")
    assert policy.url_problem("imaps://mail.example.com:993") is None


def test_require_url_raises_the_application_code() -> None:
    with pytest.raises(InvalidInputError) as caught:
        PROXY.require_url("http://u:pw@127.0.0.1:3128", code="proxies.url_refused", label="Proxy URL")

    assert caught.value.code == "proxies.url_refused"
    assert caught.value.message.startswith("Proxy URL refused: ")
    assert "pw@" not in caught.value.message
    assert PROXY.require_url("http://proxy.example.com:3128", code="x") == "http://proxy.example.com:3128"


class _Resolver:
    def __init__(self, *answers: str, error: BaseException | None = None) -> None:
        self.answers = list(answers)
        self.error = error
        self.calls: list[tuple[str, int]] = []

    async def __call__(self, host: str, port: int) -> list[str]:
        self.calls.append((host, port))
        if self.error is not None:
            raise self.error
        return self.answers


def test_a_name_resolving_to_a_private_address_is_refused_at_dial_time() -> None:
    resolver = _Resolver("93.184.215.14", "10.0.0.5")

    problem = asyncio.run(PROXY.resolved_url_problem("socks5://proxy.example.com", resolve=resolver))

    assert problem == "proxy.example.com resolves to a private or special-purpose address"
    assert resolver.calls == [("proxy.example.com", 1080)]


def test_a_name_resolving_to_public_addresses_passes() -> None:
    resolver = _Resolver("93.184.215.14", "2606:4700:4700::1111")

    assert asyncio.run(PROXY.resolved_url_problem("http://proxy.example.com:3128", resolve=resolver)) is None
    assert resolver.calls == [("proxy.example.com", 3128)]


def test_literals_and_loopback_names_are_judged_without_calling_the_resolver() -> None:
    resolver = _Resolver("93.184.215.14")

    assert asyncio.run(PROXY.resolved_url_problem("http://127.0.0.1:3128", resolve=resolver))
    assert asyncio.run(PROXY.resolved_host_problem("localhost", 80, resolve=resolver))
    assert asyncio.run(PROXY.resolved_host_problem("8.8.8.8", 80, resolve=resolver)) is None
    assert resolver.calls == []


def test_a_name_that_does_not_resolve_is_left_to_the_dial() -> None:
    failing = _Resolver(error=socket.gaierror(socket.EAI_NONAME, "Name or service not known"))

    assert asyncio.run(PROXY.resolved_host_problem("gone.example.com", 80, resolve=failing)) is None


def test_a_hanging_resolver_is_cut_off_by_the_policy_timeout() -> None:
    async def hang(_host: str, _port: int) -> list[str]:
        await asyncio.sleep(30)
        return ["10.0.0.1"]

    policy = OutboundTargetPolicy(resolve_timeout_seconds=0.05)

    assert asyncio.run(policy.resolved_host_problem("slow.example.com", 80, resolve=hang)) is None


def test_the_system_resolver_is_used_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, int]] = []

    async def getaddrinfo(self, host, port, *args, **kwargs):  # noqa: ANN001, ANN202
        seen.append((host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)

    problem = asyncio.run(STRICT.resolved_url_problem("https://rebound.example.com"))

    assert problem == "rebound.example.com resolves to a loopback address"
    assert seen == [(b"rebound.example.com", 443)]


def test_require_resolved_url_raises_the_application_code() -> None:
    resolver = _Resolver("192.168.1.1")

    with pytest.raises(InvalidInputError) as caught:
        asyncio.run(
            PROXY.require_resolved_url(
                "http://u:pw@lan-proxy.example.com:3128", code="mail.proxy_refused", resolve=resolver
            )
        )

    assert caught.value.code == "mail.proxy_refused"
    assert caught.value.message == (
        "URL refused: lan-proxy.example.com resolves to a private or special-purpose address"
    )
    assert "pw@" not in caught.value.message


def test_parse_networks_reads_operator_lists_and_names_a_bad_entry() -> None:
    assert parse_networks("") == ()
    assert parse_networks(None) == ()
    assert parse_networks("10.1.2.3/8, 192.168.1.5 fd00::/8") == (
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("192.168.1.5/32"),
        ipaddress.ip_network("fd00::/8"),
    )
    with pytest.raises(ValueError, match="'10.0.0.0/33'"):
        parse_networks("10.0.0.0/8,10.0.0.0/33")


def test_connected_networks_are_the_directly_attached_routes() -> None:
    route_table = (
        "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
        "eth0\t00000000\t010011AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
        "eth0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
        "eth1\t0000A8C0\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
        "eth1\t00000A0A\t0101A8C0\t0003\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
    )

    assert connected_ipv4_networks(route_table) == (
        ipaddress.ip_network("172.17.0.0/16"),
        ipaddress.ip_network("192.168.0.0/24"),
    )


def test_connected_ipv6_networks_are_the_directly_attached_routes() -> None:
    none = "0" * 32
    route_table = "".join(
        f"{destination} {length} {none} 00 {gateway} 00000100 00000001 00000000 {flags} {device}\n"
        for destination, length, gateway, flags, device in (
            # A Docker network with IPv6, its route to elsewhere and the default route.
            ("fd00000000170000" + "0" * 16, "40", none, "00000001", "    eth0"),
            ("fd00000000990000" + "0" * 16, "40", "fd000000001700000000000000000001", "00000003", "eth0"),
            (none, "00", "fd000000001700000000000000000001", "00000003", "    eth0"),
            ("fe80" + "0" * 28, "40", none, "00000001", "    eth0"),
            # Loopback, the host's own address, multicast and the reject route.
            ("0" * 31 + "1", "80", none, "80200001", "      lo"),
            ("fd000000001700000000000000000002", "80", none, "80200001", "    eth0"),
            ("ff" + "0" * 30, "08", none, "00000001", "    eth0"),
            (none, "00", none, "00200200", "      lo"),
        )
    )

    assert connected_ipv6_networks(route_table) == (
        ipaddress.ip_network("fd00:0:17::/64"),
        ipaddress.ip_network("fe80::/64"),
        ipaddress.ip_network("fd00:0:17::2/128"),
    )
    assert connected_ipv6_networks("not a route table\n") == ()


def test_a_neighbour_on_the_containers_ipv6_network_is_refused(tmp_path, monkeypatch) -> None:
    none = "0" * 32
    routes = tmp_path / "ipv6_route"
    routes.write_text(
        f"fd00000000170000{'0' * 16} 40 {none} 00 {none} 00000100 00000001 00000000 00000001 eth0\n"
    )
    monkeypatch.setattr("inator_backend_kit.outbound_targets._PROC_NET_IPV6_ROUTE", str(routes))
    policy = OutboundTargetPolicy(allow_private=True, denied_networks=connected_networks())

    assert policy.address_problem(ipaddress.ip_address("fd00:0:17::5")) is not None
    assert policy.address_problem(ipaddress.ip_address("fd00:0:18::5")) is None


def test_a_policy_needs_a_scheme_and_a_positive_timeout() -> None:
    with pytest.raises(ValueError):
        OutboundTargetPolicy(schemes=frozenset())
    with pytest.raises(ValueError):
        OutboundTargetPolicy(resolve_timeout_seconds=0)


@pytest.mark.parametrize("url", ["http://ß.evil.example/", "http://127。0。0。1/", "http://bücher.example:3128"])
def test_a_non_ascii_host_is_refused_until_written_in_its_xn_form(url: str) -> None:
    resolver = _Resolver("93.184.215.14")

    assert "xn--" in (PROXY.url_problem(url) or "")
    assert "xn--" in (asyncio.run(PROXY.resolved_url_problem(url, resolve=resolver)) or "")
    assert resolver.calls == []
    assert PROXY.url_problem("http://xn--zca.evil.example/") is None


def _socket_like_getaddrinfo(seen: list[object], answer: str) -> object:
    async def getaddrinfo(self, host, port, *args, **kwargs):  # noqa: ANN001, ANN202
        seen.append(host)
        # socket.getaddrinfo encodes a str host with Python's IDNA 2003
        # codec, which is not what an httpx client sends.
        encoded = host if isinstance(host, bytes) else host.encode("idna")
        if b".." in encoded:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answer, port))]

    return getaddrinfo


def test_the_system_resolver_is_asked_for_the_exact_ascii_name(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", _socket_like_getaddrinfo(seen, "10.0.0.1"))

    assert asyncio.run(STRICT.resolved_url_problem("http://a..b/")) is None
    assert asyncio.run(STRICT.resolved_url_problem("http://XN--ZCA.example/"))
    assert seen == [b"a..b", b"xn--zca.example"]


def test_a_resolver_that_cannot_encode_the_name_leaves_it_to_the_dial() -> None:
    failing = _Resolver(error=UnicodeError("label empty or too long"))

    assert asyncio.run(PROXY.resolved_host_problem("a..b", 80, resolve=failing)) is None


def test_a_resolved_problem_never_tells_the_caller_the_internal_address() -> None:
    for answer in ("10.0.0.5", "fd12:3456::7", "::ffff:172.18.0.3"):
        problem = asyncio.run(PROXY.resolved_host_problem("postgres", 5432, resolve=_Resolver(answer)))

        assert problem is not None and problem.startswith("postgres resolves to a")
        assert answer not in problem and answer.rsplit(":", 1)[-1] not in problem


@pytest.mark.parametrize(
    ("host", "problem"),
    [
        ("127.0.0.1", "127.0.0.1 is a loopback address"),
        ("::ffff:127.0.0.1", "::ffff:127.0.0.1 reaches 127.0.0.1, which is a loopback address"),
        ("2002:a9fe:a9fe::", "2002:a9fe:a9fe:: reaches 169.254.169.254, which is a cloud metadata address"),
    ],
)
def test_a_typed_address_is_named_with_what_it_reaches(host: str, problem: str) -> None:
    assert OutboundTargetPolicy(allow_private=True).host_problem(host) == problem


@pytest.mark.parametrize("address", ["169.254.169.254", "fd00:ec2::254", "fd20:ce::254", "100.100.100.200"])
def test_metadata_endpoints_stay_refused_when_private_targets_are_allowed(address: str) -> None:
    policy = OutboundTargetPolicy(allow_private=True, allowed_networks=parse_networks("fd00::/8 100.64.0.0/10"))

    assert policy.address_problem(_address(address)) == "a cloud metadata address"


class _RebindingResolver:
    """A name that answers a public address first and loopback afterwards."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, host: str, port: int) -> list[str]:
        self.calls += 1
        return ["93.184.215.14"] if self.calls == 1 else ["127.0.0.1"]


def test_a_checked_target_hands_out_the_addresses_it_judged_from_one_resolution() -> None:
    resolver = _RebindingResolver()

    target = asyncio.run(
        PROXY.checked_url("http://rebind.example.com:3128", resolve=resolver)
    )

    assert target.problem is None
    assert target.addresses == (_address("93.184.215.14"),)
    assert (target.host, target.port) == ("rebind.example.com", 3128)
    # The caller dials target.addresses; the name is never asked again, so
    # its second answer (loopback) cannot be reached.
    assert resolver.calls == 1


def test_one_refused_address_among_the_answers_refuses_the_target_and_returns_none() -> None:
    resolver = _Resolver("93.184.215.14", "2606:4700::1111", "10.0.0.5")

    target = asyncio.run(PROXY.checked_host("mixed.example.com", 1080, resolve=resolver))

    assert target.problem == "mixed.example.com resolves to a private or special-purpose address"
    assert target.addresses == ()


def test_a_checked_target_lists_each_accepted_address_once_in_resolver_order() -> None:
    resolver = _Resolver(
        "2606:4700::1111", "93.184.215.14", "not-an-address", "93.184.215.14"
    )

    target = asyncio.run(PROXY.checked_host("dual.example.com", 443, resolve=resolver))

    assert target.problem is None
    assert target.addresses == (_address("2606:4700::1111"), _address("93.184.215.14"))


@pytest.mark.parametrize(
    ("host", "address"),
    [("8.8.8.8", "8.8.8.8"), ("134744072", "8.8.8.8"), ("[2606:4700::1111]", "2606:4700::1111")],
)
def test_a_typed_address_is_its_own_checked_address_without_dns(host: str, address: str) -> None:
    resolver = _Resolver("127.0.0.1")

    target = asyncio.run(PROXY.checked_url(f"http://{host}:3128", resolve=resolver))

    assert target.problem is None
    assert target.addresses == (_address(address),)
    assert resolver.calls == []


def test_a_refused_typed_address_has_a_problem_and_nothing_to_dial() -> None:
    target = asyncio.run(PROXY.checked_host("127.1", 80, resolve=_Resolver("8.8.8.8")))

    assert target.problem == "127.0.0.1 is a loopback address"
    assert target.addresses == ()


def test_a_name_that_does_not_resolve_leaves_nothing_to_dial() -> None:
    failing = _Resolver(error=socket.gaierror("no such host"))

    target = asyncio.run(PROXY.checked_host("gone.example.com", 80, resolve=failing))

    assert target.problem is None
    assert target.addresses == ()


def test_a_checked_url_uses_the_scheme_default_port_and_reports_url_problems() -> None:
    resolver = _Resolver("93.184.215.14")

    target = asyncio.run(PROXY.checked_url("socks5://user:pw@proxy.example.com", resolve=resolver))
    assert (target.host, target.port) == ("proxy.example.com", 1080)
    assert resolver.calls == [("proxy.example.com", 1080)]

    refused = asyncio.run(PROXY.checked_url("ftp://user:pw@proxy.example.com", resolve=resolver))
    assert "scheme" in (refused.problem or "")
    assert (refused.host, refused.port, refused.addresses) == ("", 0, ())
    assert len(resolver.calls) == 1


def test_an_operator_allowed_network_is_returned_as_dialable() -> None:
    lan = OutboundTargetPolicy(
        schemes=frozenset({"http"}), allowed_networks=parse_networks("10.20.0.0/16")
    )

    allowed = asyncio.run(lan.checked_host("nas.lan", 80, resolve=_Resolver("10.20.0.7")))
    refused = asyncio.run(lan.checked_host("nas.lan", 80, resolve=_Resolver("10.30.0.7")))

    assert allowed.addresses == (_address("10.20.0.7"),)
    assert refused.problem and refused.addresses == ()


def test_require_checked_url_returns_the_target_or_raises_the_application_code() -> None:
    target = asyncio.run(
        PROXY.require_checked_url(
            "http://proxy.example.com:3128", code="x", resolve=_Resolver("93.184.215.14")
        )
    )
    assert target.addresses == (_address("93.184.215.14"),)

    with pytest.raises(InvalidInputError) as caught:
        asyncio.run(
            PROXY.require_checked_url(
                "http://user:pw@db.internal:3128",
                code="mail.proxy_refused",
                label="Proxy",
                resolve=_Resolver("10.0.0.5"),
            )
        )
    assert caught.value.code == "mail.proxy_refused"
    assert caught.value.message == (
        "Proxy refused: db.internal resolves to a private or special-purpose address"
    )


@pytest.mark.parametrize("address", ["fec0::1", "feff:ffff::1"])
def test_site_local_ipv6_is_refused_although_python_calls_it_global(address: str) -> None:
    problem = STRICT.address_problem(_address(address))

    assert problem is not None and "site-local" in problem
    # An operator who routes it on purpose can still open it.
    assert OutboundTargetPolicy(allowed_networks=parse_networks("fec0::/10")).address_problem(
        _address(address)
    ) is None


def test_oracle_cloud_metadata_stays_refused_when_private_targets_are_allowed() -> None:
    policy = OutboundTargetPolicy(allow_private=True)

    assert policy.url_problem("http://192.0.0.192/opc/v1/instance/") is not None
    assert policy.address_problem(_address("192.0.0.192")) == "a cloud metadata address"


@pytest.mark.parametrize(
    "url", ["http://%31%32%37.0.0.1/", "http://local%68ost/", "http://example%2ecom/"]
)
def test_a_percent_encoded_host_is_refused_before_any_resolution(url: str) -> None:
    async def resolver(host: str, port: int) -> list[str]:
        raise AssertionError("a percent-encoded host must not be resolved")

    problem = STRICT.url_problem(url)
    resolved = asyncio.run(STRICT.resolved_url_problem(url, resolve=resolver))

    assert problem is not None and "percent" in problem
    assert resolved is not None and "percent" in resolved


# NAT64 (RFC 6052): on an IPv6-only host behind DNS64 an IPv4-only name
# resolves into 64:ff9b::/96 and the translator dials the IPv4 address it
# carries, so that address is what the policy must judge.


@pytest.mark.parametrize(
    ("address", "reason"),
    [
        ("64:ff9b::7f00:1", "loopback"),  # 127.0.0.1
        ("64:ff9b::a9fe:a9fe", "metadata"),  # 169.254.169.254
        ("64:ff9b::c0a8:132", "private"),  # 192.168.1.50
        ("64:ff9b:1::7f00:1", "loopback"),  # local-use block, /96 prefix carved from it
    ],
)
def test_a_nat64_address_is_named_by_the_ipv4_address_it_is_translated_to(
    address: str, reason: str
) -> None:
    problem = STRICT.host_problem(address)

    assert problem is not None and reason in problem


def test_allowing_the_nat64_prefix_does_not_let_the_embedded_loopback_or_metadata_through() -> None:
    policy = OutboundTargetPolicy(allowed_networks=parse_networks("64:ff9b::/96; 64:ff9b:1::/48"))

    assert "loopback" in (policy.address_problem(_address("64:ff9b::7f00:1")) or "")
    assert "metadata" in (policy.address_problem(_address("64:ff9b::a9fe:a9fe")) or "")
    assert "loopback" in (policy.address_problem(_address("64:ff9b:1::7f00:1")) or "")


def test_a_nat64_address_of_a_public_ipv4_server_is_dialable_like_that_server() -> None:
    assert STRICT.address_problem(_address("64:ff9b::808:808")) is None


def test_a_nat64_address_of_an_allowed_lan_server_is_dialable() -> None:
    policy = OutboundTargetPolicy(allowed_networks=parse_networks("192.168.1.0/24"))

    assert policy.address_problem(_address("64:ff9b::c0a8:132")) is None
    assert policy.address_problem(_address("64:ff9b::c0a8:232")) is not None


def test_a_name_that_dns64_maps_onto_loopback_is_refused_at_dial_time() -> None:
    async def dns64(host: str, port: int) -> list[str]:
        return ["64:ff9b::7f00:1"]

    problem = asyncio.run(STRICT.resolved_url_problem("https://ntfy.example/t", resolve=dns64))

    assert problem == "ntfy.example resolves to a loopback address"


def test_a_deployment_nat64_prefix_is_judged_by_its_embedded_address() -> None:
    custom = parse_networks("2001:67c:64::/96")
    policy = OutboundTargetPolicy(nat64_networks=custom)

    assert STRICT.address_problem(_address("2001:67c:64::7f00:1")) is None
    assert "loopback" in (policy.address_problem(_address("2001:67c:64::7f00:1")) or "")
    assert policy.address_problem(_address("2001:67c:64::808:808")) is None


def test_a_denied_nat64_prefix_is_refused_whatever_it_carries() -> None:
    policy = OutboundTargetPolicy(denied_networks=parse_networks("64:ff9b::/96"))

    assert "denied" in (policy.address_problem(_address("64:ff9b::808:808")) or "")


def test_a_local_use_nat64_prefix_is_judged_by_every_layout_until_the_deployment_names_it() -> None:
    # Carved as 64:ff9b:1:abcd::/96, this carries 127.0.0.1; read as the /48
    # it would be the public 171.205.0.0.
    address = _address("64:ff9b:1:abcd::7f00:1")
    public = _address("64:ff9b:1:abcd::808:808")
    named = OutboundTargetPolicy(
        nat64_networks=(*DEFAULT_NAT64_NETWORKS, ipaddress.IPv6Network("64:ff9b:1:abcd::/96"))
    )

    assert "loopback" in (STRICT.address_problem(address) or "")
    assert STRICT.address_problem(public) is not None
    assert "loopback" in (named.address_problem(address) or "")
    assert named.address_problem(public) is None


def test_a_short_nat64_prefix_carries_the_ipv4_address_around_the_u_octet() -> None:
    # RFC 6052 /48: 127.0 in bits 48-63, bits 64-71 zero, 0.1 in bits 72-87.
    policy = OutboundTargetPolicy(nat64_networks=parse_networks("2001:67c:64::/48"))  # type: ignore[arg-type]

    assert "127.0.0.1" in (policy.host_problem("2001:67c:64:7f00:0:100::") or "")
    assert policy.address_problem(_address("2001:67c:64:808:8:800::")) is None


@pytest.mark.parametrize("prefix", ["10.0.0.0/8", "2001:67c:64::/120", "2001:67c:64::/50"])
def test_a_nat64_prefix_must_be_ipv6_and_at_most_96_bits(prefix: str) -> None:
    with pytest.raises(ValueError, match="NAT64"):
        OutboundTargetPolicy(nat64_networks=parse_networks(prefix))  # type: ignore[arg-type]


def test_an_ipv4_mapped_address_reaches_its_ipv4_address_even_inside_an_allowed_lan() -> None:
    policy = OutboundTargetPolicy(allowed_networks=parse_networks("192.168.1.0/24"))

    assert policy.address_problem(_address("::ffff:192.168.1.50")) is None
    assert "loopback" in (policy.address_problem(_address("::ffff:127.0.0.1")) or "")


def test_an_ipv4_mapped_address_ignores_ipv6_denied_networks() -> None:
    # Denying all of IPv6 (as a gateway policy does with the complement of
    # its own networks) leaves ::ffff:192.168.1.5 what 192.168.1.5 is.
    policy = OutboundTargetPolicy(
        allowed_networks=parse_networks("192.168.0.0/16"), denied_networks=parse_networks("::/0")
    )

    assert policy.address_problem(_address("192.168.1.5")) is None
    assert policy.address_problem(_address("::ffff:192.168.1.5")) is None
    assert "denied" in (policy.address_problem(_address("64:ff9b::c0a8:105")) or "")


def test_loopback_is_allowed_only_by_a_network_that_covers_it() -> None:
    lan = OutboundTargetPolicy(allowed_networks=parse_networks("192.168.1.0/24, 10.0.0.0/8"))
    loopback = OutboundTargetPolicy(allowed_networks=parse_networks("127.0.0.0/8, ::1"))

    assert "loopback" in (lan.address_problem(_address("127.0.0.1")) or "")
    assert loopback.address_problem(_address("127.0.0.1")) is None
    assert loopback.address_problem(_address("::1")) is None
    assert "loopback name" in (loopback.host_problem("localhost") or "")


def test_parse_networks_also_reads_semicolon_lists() -> None:
    assert parse_networks("192.168.1.0/24;10.0.0.0/8") == (
        ipaddress.ip_network("192.168.1.0/24"),
        ipaddress.ip_network("10.0.0.0/8"),
    )
