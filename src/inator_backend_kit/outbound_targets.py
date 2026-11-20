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

Problems are sentences that name the host, never the URL, because proxy URLs
carry credentials. For a name they say what kind of address it resolves to,
not which: where an internal name lives is itself what must not leak.
"""

from __future__ import annotations

import asyncio
import ipaddress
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
    """Networks from a comma- or space-separated list of CIDRs or addresses.

    Meant for operator settings such as an allow-list of LAN proxy networks.
    Host bits are ignored (``10.1.2.3/8`` is ``10.0.0.0/8``). An entry that
    is not a network raises ``ValueError`` naming it.
    """
    networks: list[IPNetwork] = []
    for entry in (value or "").replace(",", " ").split():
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


def _judged_addresses(address: IPAddress) -> tuple[IPAddress, ...]:
    """The addresses a dial to ``address`` really reaches."""
    if isinstance(address, ipaddress.IPv4Address):
        return (address,)
    if address.ipv4_mapped is not None:
        return (address.ipv4_mapped,)
    embedded: list[IPAddress] = [address]
    if address.sixtofour is not None:
        embedded.append(address.sixtofour)
    return tuple(embedded)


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
      ``connected_ipv4_networks()`` when private targets are allowed.
    """

    schemes: frozenset[str] = HTTP_SCHEMES
    ports: frozenset[int] | None = None
    allow_private: bool = False
    allowed_networks: tuple[IPNetwork, ...] = ()
    denied_networks: tuple[IPNetwork, ...] = ()
    default_ports: Mapping[str, int] = field(default=DEFAULT_PORTS_BY_SCHEME)
    resolve_timeout_seconds: float = DEFAULT_RESOLVE_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        object.__setattr__(self, "schemes", frozenset(s.lower() for s in self.schemes))
        if self.ports is not None:
            object.__setattr__(self, "ports", frozenset(self.ports))
        object.__setattr__(self, "allowed_networks", tuple(self.allowed_networks))
        object.__setattr__(self, "denied_networks", tuple(self.denied_networks))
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
        for judged in _judged_addresses(address):
            problem = self._single_address_problem(judged)
            if problem is not None:
                return judged, problem
        return None

    def _single_address_problem(self, address: IPAddress) -> str | None:
        if address.version == 6 and address.scope_id is not None:
            address = ipaddress.IPv6Address(int(address))
        if address in METADATA_ADDRESSES:
            return "a cloud metadata address"
        for network in self.denied_networks:
            if address.version == network.version and address in network:
                return "an address in a denied network"
        for network in self.allowed_networks:
            if address.version == network.version and address in network:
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


__all__ = [
    "AddressResolver",
    "CheckedTarget",
    "DEFAULT_PORTS_BY_SCHEME",
    "DEFAULT_RESOLVE_TIMEOUT_SECONDS",
    "HTTP_SCHEMES",
    "METADATA_ADDRESSES",
    "OutboundTargetPolicy",
    "connected_ipv4_networks",
    "parse_ip_literal",
    "parse_networks",
]
