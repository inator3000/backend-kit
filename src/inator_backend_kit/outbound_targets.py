"""Which user-supplied hosts and URLs an application may dial.

A proxy URL, a webhook, an IMAP host: whenever a user types in where the
backend should connect, the backend becomes a way into its own network.
Loopback services, the database next to it, the LAN behind it and the cloud
metadata endpoint all answer a connection from the backend that they would
never answer from the internet. Even a refused connection leaks something:
the error an application returns for a closed, an open and a filtered port
differs, which turns the endpoint into a port scanner.

``OutboundTargetPolicy`` refuses those targets. By default only public
addresses pass; an application that must reach a LAN service widens the
policy explicitly (``allow_private`` or ``allowed_networks``), usually from
an operator setting.

Check twice. Check what is written without DNS (``url_problem``,
``host_problem``): an IP literal, a numeric form such as ``127.1``, and
``localhost`` names are judged at once. Check again right before the dial
(``resolved_url_problem``, ``resolved_host_problem``), because a name can
change what it resolves to after it was stored. The client that dials
resolves the name once more, so the second check narrows DNS rebinding
rather than closing it: a name can answer a public address to the check and
a loopback one to the dial. ``checked_url`` and ``checked_host`` close it.
They resolve once, judge every address and return the addresses they
judged (``CheckedTarget``), so the caller dials one of those and the name is
never resolved again.
A name that does not resolve at all is let through by the ``resolved_*``
checks: the dial fails on its own with the client's usual error.

An IPv6 address that carries an IPv4 one is judged by the IPv4 address it
reaches: IPv4-mapped (``::ffff:a.b.c.d``) and NAT64 (``64:ff9b::/96``,
``64:ff9b:1::/48`` and any ``nat64_networks``) by that address alone, 6to4
(``2002::/16``) by both. On an IPv6-only host behind DNS64 every IPv4-only
name resolves into the NAT64 prefix, so ``64:ff9b::7f00:1`` must be the
loopback address it is translated to, not a public IPv6 address.

Problems are sentences that name the host, never the URL, because proxy URLs
carry credentials. For a name they say what kind of address it resolves to,
not which: where an internal name lives is itself what must not leak.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from urllib.parse import urlsplit

from .errors import InvalidInputError

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
type IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
type AddressResolver = Callable[[str, int], Awaitable[Sequence[str]]]

HTTP_SCHEMES = frozenset({"http", "https"})
DEFAULT_PORTS_BY_SCHEME: Mapping[str, int] = MappingProxyType(
    {
        "http": 80,
        "https": 443,
        "socks4": 1080,
        "socks4a": 1080,
        "socks5": 1080,
        "socks5h": 1080,
    }
)
# A resolver that hangs must not hold a request for long; the dial itself
# would time out on the same resolver anyway.
DEFAULT_RESOLVE_TIMEOUT_SECONDS = 5.0
# Cloud instance metadata endpoints. Some sit in ranges an operator may open
# for LAN targets (CGNAT, ULA) or are public, so they are refused on their own.
METADATA_ADDRESSES: frozenset[IPAddress] = frozenset(
    ipaddress.ip_address(address)
    for address in (
        "169.254.169.254",  # AWS, GCP, Azure, OpenStack, DigitalOcean, ...
        "169.254.170.2",  # AWS ECS task metadata
        "fd00:ec2::254",  # AWS IPv6
        "fd20:ce::254",  # GCP IPv6
        "100.100.100.200",  # Alibaba Cloud
        "168.63.129.16",  # Azure wire server
        "192.0.0.192",  # Oracle Cloud (the older endpoint)
    )
)
_PROC_NET_ROUTE = "/proc/net/route"
_PROC_NET_IPV6_ROUTE = "/proc/net/ipv6_route"
# RFC 6052's well-known prefix and RFC 8215's local-use block. Python counts
# both reserved (they sit in ::/8), which hides the IPv4 address they carry.
DEFAULT_NAT64_NETWORKS: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)
# Prefix lengths RFC 6052 defines an IPv4 embedding for, the usual one first.
_NAT64_PREFIX_LENGTHS = (96, 64, 56, 48, 40, 32)
# RFC 8215 hands out this /48 as a block to carve a NAT64 prefix from, so its
# layout is unknown until the deployment names its own prefix.
_NAT64_LOCAL_USE_BLOCK = ipaddress.IPv6Network("64:ff9b:1::/48")


def parse_ip_literal(value: str | None) -> IPAddress | None:
    """The address an IP literal names (``[v6]`` accepted), else None."""
    text = (value or "").strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if not text:
        return None
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def _numeric_ipv4(name: str) -> ipaddress.IPv4Address | None:
    # The C resolver reads `127.1`, `0x7f000001` and `2130706433` as
    # addresses, not names; so does every client built on it.
    try:
        return ipaddress.IPv4Address(socket.inet_aton(name))
    except OSError:
        return None


def _host_address(host: str) -> IPAddress | None:
    text = host.strip()
    return parse_ip_literal(text) or _numeric_ipv4(text.rstrip("."))


def parse_networks(value: str | None) -> tuple[IPNetwork, ...]:
    """Networks from a comma-, semicolon- or space-separated list of CIDRs or addresses.

    Meant for operator settings such as an allow-list of LAN proxy networks.
    Host bits are ignored (``10.1.2.3/8`` is ``10.0.0.0/8``). An entry that
    is not a network raises ``ValueError`` naming it.
    """
    networks: list[IPNetwork] = []
    for entry in (value or "").replace(",", " ").replace(";", " ").split():
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError as exc:
            raise ValueError(f"{entry!r} is not an IP network") from exc
    return tuple(networks)


def _hex_to_ipv4(word: str) -> ipaddress.IPv4Address:
    # /proc/net/route stores addresses as little-endian hex words.
    return ipaddress.IPv4Address(int.from_bytes(bytes.fromhex(word)[::-1], "big"))


def connected_ipv4_networks(route_table: str | None = None) -> tuple[IPNetwork, ...]:
    """The IPv4 networks this host is directly attached to (Linux).

    Inside a container these are the networks its siblings (database,
    migration jobs) listen on. An application that allows private targets
    passes them in ``denied_networks``. Read from ``/proc/net/route``; an
    unreadable table gives no networks.
    """
    if route_table is None:
        try:
            with open(_PROC_NET_ROUTE, encoding="ascii") as handle:
                route_table = handle.read()
        except OSError:
            return ()
    networks: list[IPNetwork] = []
    for line in route_table.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 8:
            continue
        destination, gateway, mask = fields[1], fields[2], fields[7]
        try:
            if int(gateway, 16) != 0 or int(mask, 16) == 0:
                continue  # reached through a gateway, or the default route
            network = ipaddress.IPv4Network(
                (_hex_to_ipv4(destination), str(_hex_to_ipv4(mask))), strict=False
            )
        except ValueError:
            continue
        networks.append(network)
    return tuple(networks)


def connected_ipv6_networks(route_table: str | None = None) -> tuple[IPNetwork, ...]:
    """The IPv6 networks this host is directly attached to (Linux).

    The IPv6 side of :func:`connected_ipv4_networks`: a Docker network with
    IPv6 enabled gives its containers addresses of their own there. Read from
    ``/proc/net/ipv6_route``; an unreadable table gives no networks.
    """
    if route_table is None:
        try:
            with open(_PROC_NET_IPV6_ROUTE, encoding="ascii") as handle:
                route_table = handle.read()
        except OSError:
            return ()
    networks: list[IPNetwork] = []
    for line in route_table.splitlines():
        fields = line.split()
        if len(fields) != 10 or fields[9] == "lo":
            continue
        try:
            length = int(fields[1], 16)
            if int(fields[4], 16) != 0 or length == 0:
                continue  # reached through a gateway, or the default route
            address = ipaddress.IPv6Address(bytes.fromhex(fields[0]))
            network = ipaddress.IPv6Network((address, length), strict=False)
        except ValueError:
            continue
        if not network.is_multicast and network not in networks:
            networks.append(network)
    return tuple(networks)


def connected_networks() -> tuple[IPNetwork, ...]:
    """Every network this host is directly attached to, IPv4 and IPv6 (Linux).

    What an application that allows private targets passes in
    ``denied_networks``, so that no address family reaches its siblings.
    """
    return (*connected_ipv4_networks(), *connected_ipv6_networks())


def _nat64_embedded(
    address: ipaddress.IPv6Address, prefix_length: int
) -> ipaddress.IPv4Address:
    # RFC 6052 section 2.2: bits 64-71 are the zero "u" octet and never hold
    # IPv4 bits; drop them and the IPv4 address starts right after the prefix.
    value = int(address)
    packed = ((value >> 64) << 56) | (value & ((1 << 56) - 1))
    start = prefix_length if prefix_length <= 64 else prefix_length - 8
    return ipaddress.IPv4Address((packed >> (120 - start - 32)) & 0xFFFFFFFF)


def _nat64_candidates(
    address: ipaddress.IPv6Address, nat64_networks: Sequence[ipaddress.IPv6Network]
) -> tuple[ipaddress.IPv4Address, ...]:
    """Every IPv4 address ``address`` may be translated to, or () if it is not NAT64.

    The longest NAT64 prefix that holds the address decides where the IPv4
    address sits. In the local-use block (``64:ff9b:1::/48``) without a
    longer prefix of the deployment's, every embedding a prefix carved from
    it could use is a candidate, and each must pass.
    """
    containing = [network for network in nat64_networks if address in network]
    if not containing:
        return ()
    prefix = max(containing, key=lambda network: network.prefixlen)
    if prefix == _NAT64_LOCAL_USE_BLOCK:
        lengths = tuple(n for n in _NAT64_PREFIX_LENGTHS if n >= prefix.prefixlen)
    else:
        lengths = (prefix.prefixlen,)
    candidates: list[ipaddress.IPv4Address] = []
    for length in lengths:
        embedded = _nat64_embedded(address, length)
        if embedded not in candidates:
            candidates.append(embedded)
    return tuple(candidates)


def _judged_addresses(
    address: IPAddress,
    nat64_networks: Sequence[ipaddress.IPv6Network] = DEFAULT_NAT64_NETWORKS,
) -> tuple[IPAddress, ...]:
    """The addresses a dial to ``address`` really reaches."""
    if isinstance(address, ipaddress.IPv4Address):
        return (address,)
    if address.ipv4_mapped is not None:
        return (address.ipv4_mapped,)
    nat64 = _nat64_candidates(address, nat64_networks)
    if nat64:
        return nat64
    embedded: list[IPAddress] = [address]
    if address.sixtofour is not None:
        embedded.append(address.sixtofour)
    return tuple(embedded)


def _unscoped(address: IPAddress) -> IPAddress:
    if address.version == 6 and address.scope_id is not None:
        return ipaddress.IPv6Address(int(address))
    return address


async def _system_addresses(host: str, port: int) -> list[str]:
    # Bytes, so the name looked up is exactly the ASCII name a client sends:
    # a str would go through Python's IDNA 2003 codec first.
    infos = await asyncio.get_running_loop().getaddrinfo(
        host.encode("ascii"), port, type=socket.SOCK_STREAM
    )
    return [str(sockaddr[0]) for _family, _type, _proto, _name, sockaddr in infos]


@dataclass(frozen=True, slots=True)
class CheckedTarget:
    """One resolution of a target, judged: dial ``addresses``, not ``host``.

    - ``problem``: why the target is refused, or None. A refused target has
      no addresses.
    - ``addresses``: every address the host resolved to, in the resolver's
      order, each accepted by the policy; the address itself for an IP
      literal. Empty without a problem when the name did not resolve: there
      is nothing to dial, and dialling the name instead would resolve it a
      second time.
    - ``host`` and ``port``: the target as written, for a TLS server name,
      a ``Host`` header or a log line. Empty and 0 when a URL could not be
      read as a target at all.
    """

    host: str
    port: int
    addresses: tuple[IPAddress, ...] = ()
    problem: str | None = None


@dataclass(frozen=True, slots=True)
class OutboundTargetPolicy:
    """Where the application may connect when a user chose the target.

    - ``schemes``: URL schemes accepted by ``url_problem``.
    - ``ports``: the only ports a URL may name, or None for any port. A URL
      without a port is judged by its scheme's default port
      (``default_ports``).
    - ``allow_private``: accept private and special-purpose addresses
      (RFC 1918, CGNAT, IPv6 unique-local, documentation ranges). Off by
      default. Loopback, link-local, multicast, unspecified, reserved and
      cloud metadata addresses stay refused.
    - ``allowed_networks``: networks accepted whatever their class, for an
      operator who names the LAN a service lives in. Metadata addresses stay
      refused even inside them.
    - ``denied_networks``: networks refused whatever else says, for example
      ``connected_networks()`` when private targets are allowed.
    - ``nat64_networks``: IPv6 prefixes (/32, /40, /48, /56, /64 or /96,
      RFC 6052) whose addresses are judged by the IPv4 address they embed,
      never as IPv6 addresses of their own. Defaults to the well-known
      prefix and the local-use block; a deployment with its own translator
      prefix adds it. A NAT64 address itself counts only against
      ``denied_networks``.

    Loopback is refused unless an ``allowed_networks`` entry that is itself
    loopback covers it (``127.0.0.0/8`` or part of it, ``::1``): a wide
    entry such as ``0.0.0.0/0`` does not open it. The names ``localhost``
    and ``*.localhost`` stay refused even then, so such an operator writes
    the address. The unspecified addresses (``0.0.0.0``, ``::``) are
    refused always: a dial to them reaches the host itself.
    """

    schemes: frozenset[str] = HTTP_SCHEMES
    ports: frozenset[int] | None = None
    allow_private: bool = False
    allowed_networks: tuple[IPNetwork, ...] = ()
    denied_networks: tuple[IPNetwork, ...] = ()
    nat64_networks: tuple[ipaddress.IPv6Network, ...] = DEFAULT_NAT64_NETWORKS
    default_ports: Mapping[str, int] = field(default=DEFAULT_PORTS_BY_SCHEME)
    resolve_timeout_seconds: float = DEFAULT_RESOLVE_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        object.__setattr__(self, "schemes", frozenset(s.lower() for s in self.schemes))
        if self.ports is not None:
            object.__setattr__(self, "ports", frozenset(self.ports))
        object.__setattr__(self, "allowed_networks", tuple(self.allowed_networks))
        object.__setattr__(self, "denied_networks", tuple(self.denied_networks))
        object.__setattr__(self, "nat64_networks", tuple(self.nat64_networks))
        for network in self.nat64_networks:
            if network.version != 6 or network.prefixlen not in _NAT64_PREFIX_LENGTHS:
                raise ValueError(
                    f"{network} cannot be a NAT64 prefix: "
                    "it must be IPv6 /32, /40, /48, /56, /64 or /96"
                )
        object.__setattr__(
            self,
            "default_ports",
            MappingProxyType({k.lower(): v for k, v in self.default_ports.items()}),
        )
        if not self.schemes:
            raise ValueError("OutboundTargetPolicy needs at least one scheme")
        if self.resolve_timeout_seconds <= 0:
            raise ValueError("resolve_timeout_seconds must be positive")

    def address_problem(self, address: IPAddress) -> str | None:
        """What kind of address ``address`` reaches when refused ("a loopback address"), or None."""
        verdict = self._address_verdict(address)
        return None if verdict is None else verdict[1]

    def _address_verdict(self, address: IPAddress) -> tuple[IPAddress, str] | None:
        """The address a dial really reaches and why it is refused, or None."""
        judged_addresses = _judged_addresses(address, self.nat64_networks)
        # A NAT64 address also counts against an IPv6 denied network (an
        # operator may deny the translator's prefix); an IPv4-mapped one is
        # never sent as IPv6 and is judged by its IPv4 address alone.
        if (
            address.version == 6
            and address.ipv4_mapped is None
            and address not in judged_addresses
        ):
            for network in self.denied_networks:
                if network.version == 6 and address in network:
                    return address, "an address in a denied network"
        for judged in judged_addresses:
            problem = self._single_address_problem(judged)
            if problem is not None:
                return judged, problem
        return None

    def _single_address_problem(self, address: IPAddress) -> str | None:
        address = _unscoped(address)
        if address in METADATA_ADDRESSES:
            return "a cloud metadata address"
        # A dial to 0.0.0.0 or :: reaches the host itself on Linux, so no
        # allowed network (0.0.0.0/0 included) opens it.
        if address.is_unspecified:
            return "the unspecified address"
        for network in self.denied_networks:
            if address.version == network.version and address in network:
                return "an address in a denied network"
        if self._in_allowed_network(address):
            return None
        if address.is_loopback:
            return "a loopback address"
        if address.is_link_local:
            return "a link-local address"
        # fec0::/10 was deprecated without ever being routed publicly, and
        # Python counts it global; networks still use it inside a site.
        if address.version == 6 and address.is_site_local:
            return "a site-local address"
        if address.is_multicast:
            return "a multicast address"
        if address.is_unspecified:
            return "the unspecified address"
        if address.is_reserved:
            return "a reserved address"
        if not address.is_global and not self.allow_private:
            return "a private or special-purpose address"
        return None

    def _in_allowed_network(self, address: IPAddress) -> bool:
        for network in self.allowed_networks:
            if address.version != network.version or address not in network:
                continue
            # Loopback is opened only by an entry that is loopback itself
            # (127.0.0.0/8 or part of it, ::1), never by a wide one such as
            # 0.0.0.0/0 that merely covers it.
            if address.is_loopback and not network.is_loopback:
                continue
            return True
        return False

    def allowed_network_covers(self, address: IPAddress) -> bool:
        """Whether every address a dial to ``address`` reaches is accepted
        because an ``allowed_networks`` entry names it, not because it is
        public or ``allow_private`` is on. For a caller that relaxes
        something else (plain http) only for a network an operator named."""
        if self._address_verdict(address) is not None:
            return False
        return all(
            self._in_allowed_network(_unscoped(judged))
            for judged in _judged_addresses(address, self.nat64_networks)
        )

    def host_problem(self, host: str) -> str | None:
        """Why ``host`` may not be dialled, judged without DNS, or None."""
        address = _host_address(host)
        if address is not None:
            verdict = self._address_verdict(address)
            if verdict is None:
                return None
            reached, problem = verdict
            if reached == address:
                return f"{address} is {problem}"
            return f"{address} reaches {reached}, which is {problem}"
        name = host.strip().rstrip(".").lower()
        if not name:
            return "the host is empty"
        if "%" in name:
            # The check reads %31%32%37.0.0.1 as a name that does not
            # resolve; a client that decodes the host (curl) dials 127.0.0.1.
            return "the host is percent-encoded; write it as it is dialled"
        if not name.isascii():
            # Python's IDNA 2003 and a client's IDNA 2008 encode some names
            # differently (ß.example is ss.example to one and xn--zca.example
            # to the other), so the check could resolve another name than
            # the one dialled. The xn-- form means the same to both.
            return f"the host {name!r} is not ASCII; write it in its xn-- form"
        if name == "localhost" or name.endswith(".localhost"):
            return f"{name} is a loopback name"
        return None

    def _url_target(self, url: str) -> tuple[str, int] | str:
        """The URL's host and effective port, or why it cannot be a target."""
        text = url.strip()
        try:
            parts = urlsplit(text)
            port = parts.port
        except ValueError:
            return "the URL cannot be parsed"
        if any(ch.isspace() or ch == "\\" or ord(ch) < 0x20 for ch in parts.netloc):
            return "the URL cannot be parsed"
        scheme = parts.scheme.lower()
        if scheme not in self.schemes:
            allowed = ", ".join(sorted(self.schemes))
            return f"the scheme {scheme or '(none)'!r} is not one of {allowed}"
        if not parts.hostname:
            return "the URL has no host"
        if port is None:
            port = self.default_ports.get(scheme)
            if port is None:
                return f"the URL names no port and {scheme!r} has no default port"
        if port == 0:
            return "port 0 cannot be dialled"
        if self.ports is not None and port not in self.ports:
            allowed_ports = ", ".join(str(p) for p in sorted(self.ports))
            return f"port {port} is not one of {allowed_ports}"
        return parts.hostname, port

    def url_problem(self, url: str) -> str | None:
        """Why ``url`` may not be dialled, judged without DNS, or None."""
        target = self._url_target(url)
        if isinstance(target, str):
            return target
        return self.host_problem(target[0])

    async def checked_host(
        self,
        host: str,
        port: int,
        *,
        resolve: AddressResolver | None = None,
    ) -> CheckedTarget:
        """Resolve ``host`` once, judge every address and return them.

        The caller dials one of ``addresses`` and keeps ``host`` only as the
        name it presents (TLS, ``Host``); the name is not resolved again, so
        it cannot answer the dial differently than it answered the check.
        """
        name = host.strip()
        problem = self.host_problem(host)
        if problem is not None:
            return CheckedTarget(name, port, problem=problem)
        literal = _host_address(host)
        if literal is not None:
            return CheckedTarget(name, port, addresses=(literal,))
        try:
            async with asyncio.timeout(self.resolve_timeout_seconds):
                answers = await (resolve or _system_addresses)(name, port)
        except (OSError, TimeoutError, UnicodeError):
            return CheckedTarget(name, port)
        addresses: list[IPAddress] = []
        for text in answers:
            address = parse_ip_literal(text)
            if address is None or address in addresses:
                continue
            problem = self.address_problem(address)
            if problem is not None:
                # Not the address: a user must not learn where an internal
                # name (a compose service, a sibling backend) lives.
                return CheckedTarget(
                    name, port, problem=f"{name} resolves to {problem}"
                )
            addresses.append(address)
        return CheckedTarget(name, port, addresses=tuple(addresses))

    async def checked_url(
        self,
        url: str,
        *,
        resolve: AddressResolver | None = None,
    ) -> CheckedTarget:
        """``checked_host`` for the host and effective port of ``url``."""
        target = self._url_target(url)
        if isinstance(target, str):
            return CheckedTarget("", 0, problem=target)
        host, port = target
        return await self.checked_host(host, port, resolve=resolve)

    async def resolved_host_problem(
        self,
        host: str,
        port: int,
        *,
        resolve: AddressResolver | None = None,
    ) -> str | None:
        """Like ``host_problem``, and also judges every address the name resolves to."""
        return (await self.checked_host(host, port, resolve=resolve)).problem

    async def resolved_url_problem(
        self,
        url: str,
        *,
        resolve: AddressResolver | None = None,
    ) -> str | None:
        """Like ``url_problem``, and also judges what the host resolves to."""
        return (await self.checked_url(url, resolve=resolve)).problem

    def require_url(self, url: str, *, code: str, label: str = "URL") -> str:
        """Return ``url``, or raise ``InvalidInputError(code)`` saying why it is refused."""
        problem = self.url_problem(url)
        if problem is not None:
            raise InvalidInputError(code, f"{label} refused: {problem}")
        return url

    async def require_resolved_url(
        self,
        url: str,
        *,
        code: str,
        label: str = "URL",
        resolve: AddressResolver | None = None,
    ) -> str:
        """``require_url`` with the resolved check, for right before the dial."""
        problem = await self.resolved_url_problem(url, resolve=resolve)
        if problem is not None:
            raise InvalidInputError(code, f"{label} refused: {problem}")
        return url

    async def require_checked_url(
        self,
        url: str,
        *,
        code: str,
        label: str = "URL",
        resolve: AddressResolver | None = None,
    ) -> CheckedTarget:
        """``checked_url``, raising ``InvalidInputError(code)`` for a refused URL."""
        target = await self.checked_url(url, resolve=resolve)
        if target.problem is not None:
            raise InvalidInputError(code, f"{label} refused: {target.problem}")
        return target


def _env_networks(environ: Mapping[str, str], name: str) -> tuple[IPNetwork, ...]:
    try:
        return parse_networks(environ.get(name))
    except ValueError as exc:
        raise RuntimeError(
            f"{name} must list IP networks separated by commas or semicolons "
            f"(for example 192.168.1.0/24, 10.0.0.0/8): {exc}"
        ) from None


def outbound_policy_from_env(
    prefix: str,
    *,
    environ: Mapping[str, str] | None = None,
    schemes: frozenset[str] = HTTP_SCHEMES,
    ports: frozenset[int] | None = None,
) -> OutboundTargetPolicy:
    """An `OutboundTargetPolicy` an operator widens or narrows from the environment.

    - ``<PREFIX>_ALLOWED_NETWORKS``: CIDRs or addresses added to the public
      ones and accepted whatever their class (a home LAN). Loopback only
      when listed (``127.0.0.0/8``, ``::1``); metadata endpoints never.
    - ``<PREFIX>_BLOCKED_NETWORKS``: refused whatever else says.
    - ``<PREFIX>_NAT64_NETWORKS``: the deployment's own NAT64 prefixes,
      judged by the IPv4 address they embed in addition to the well-known
      ``64:ff9b::/96`` and ``64:ff9b:1::/48``.

    Lists take commas, semicolons or spaces; unset or blank is an empty
    list, so the default stays public addresses only. A bad entry raises
    ``RuntimeError`` naming the variable: call this at start-up. ``schemes``
    and ``ports`` are the policy's own.
    """
    values = os.environ if environ is None else environ
    allowed = _env_networks(values, f"{prefix}_ALLOWED_NETWORKS")
    blocked = _env_networks(values, f"{prefix}_BLOCKED_NETWORKS")
    nat64_name = f"{prefix}_NAT64_NETWORKS"
    nat64: list[ipaddress.IPv6Network] = []
    for network in _env_networks(values, nat64_name):
        if network.version != 6 or network.prefixlen not in _NAT64_PREFIX_LENGTHS:
            raise RuntimeError(
                f"{nat64_name}: {network} cannot be a NAT64 prefix; "
                "it must be IPv6 /32, /40, /48, /56, /64 or /96"
            )
        nat64.append(network)
    return OutboundTargetPolicy(
        schemes=schemes,
        ports=ports,
        allowed_networks=allowed,
        denied_networks=blocked,
        nat64_networks=DEFAULT_NAT64_NETWORKS
        + tuple(n for n in nat64 if n not in DEFAULT_NAT64_NETWORKS),
    )


__all__ = [
    "AddressResolver",
    "CheckedTarget",
    "DEFAULT_NAT64_NETWORKS",
    "DEFAULT_PORTS_BY_SCHEME",
    "DEFAULT_RESOLVE_TIMEOUT_SECONDS",
    "HTTP_SCHEMES",
    "METADATA_ADDRESSES",
    "OutboundTargetPolicy",
    "connected_ipv4_networks",
    "connected_ipv6_networks",
    "connected_networks",
    "outbound_policy_from_env",
    "parse_ip_literal",
    "parse_networks",
]
