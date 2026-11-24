"""The ntfy channel: one HTTPS POST per notification to the topic URL the
user set in Settings → Notifications, with their access token if they gave
one.

Nothing comes from the deployment: a user without a topic URL simply gets no
ntfy. A topic URL is ``https://<server>/<topic>`` (``https://ntfy.sh/…`` or
the user's own server, under a path prefix if it sits behind one). Because a
user chose where the backend connects, every URL goes through an
:class:`~inator_backend_kit.outbound_targets.OutboundTargetPolicy`: when it is
saved (without DNS) and again right before each publish, where the name is
resolved once, every address judged, and one of those addresses dialled, so
a name cannot answer the check and the dial differently. Plain http is only
for an IP address the policy lets in (a LAN server an operator opened with
``allowed_networks``); the default policy takes public addresses only.
``ntfy_policy_from_env`` reads that widening from ``NTFY_ALLOWED_NETWORKS``,
``NTFY_BLOCKED_NETWORKS`` and ``NTFY_NAT64_NETWORKS``.

Needs ``httpx`` (the ``ntfy`` extra).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from ..outbound_targets import (
    AddressResolver,
    OutboundTargetPolicy,
    outbound_policy_from_env,
    parse_ip_literal,
)

MAX_NTFY_URL_LENGTH = 512
MAX_NTFY_TOKEN_LENGTH = 256
MAX_MESSAGE_LENGTH = 4000
NTFY_PUBLIC_SERVER = "https://ntfy.sh"
# ntfy's own topic rule; the segments before it are a reverse proxy's prefix.
_TOPIC = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SEGMENT = re.compile(r"^[A-Za-z0-9._~-]+$")
_TOKEN = re.compile(r"^[\x21-\x7e]+$")


def ntfy_token_problem(token: str) -> str | None:
    """Why ``token`` cannot be an ntfy access token, or None. Never quotes it."""

    if not 0 < len(token) <= MAX_NTFY_TOKEN_LENGTH:
        return f"The access token must be 1 to {MAX_NTFY_TOKEN_LENGTH} characters"
    if not _TOKEN.fullmatch(token):
        return "The access token must not contain spaces or control characters"
    return None


def ntfy_policy_from_env(environ: Mapping[str, str] | None = None) -> OutboundTargetPolicy:
    """The topic-URL policy an operator sets with ``NTFY_*`` variables.

    Unset, it is the default policy: public addresses only. A self-hoster
    whose ntfy runs on the LAN lists that network::

        NTFY_ALLOWED_NETWORKS=192.168.1.0/24

    and ``http://192.168.1.50/things`` is accepted; ``NTFY_BLOCKED_NETWORKS``
    carves addresses back out. Loopback needs ``127.0.0.0/8`` or ``::1``
    listed, cloud metadata endpoints stay refused. A bad entry raises
    ``RuntimeError`` naming the variable, so build the sender at start-up.
    See `outbound_policy_from_env`.
    """

    return outbound_policy_from_env("NTFY", environ=environ)


def ntfy_origin(url: str) -> str:
    """The server part of a topic URL (scheme, host, port), lower-cased: a
    token belongs to one server and is not sent to another."""

    parts = urlsplit(url)
    return f"{parts.scheme.lower()}://{(parts.netloc.rpartition('@')[2]).lower()}"


@dataclass(frozen=True)
class NtfyTarget:
    """Where one user's notifications go. The token is never in ``repr``."""

    url: str
    token: str | None = None

    def __repr__(self) -> str:
        return f"NtfyTarget(url=<{len(self.url)} chars>, token={'set' if self.token else None})"


@dataclass(frozen=True)
class NtfyResult:
    """``sent``; ``retry`` (the server is down, busy or unreachable); or
    ``failed`` (it refused, or the URL is not one the backend may dial, which
    a retry will not change). ``error`` is a short reason that names no topic
    and no token."""

    status: Literal["sent", "retry", "failed"]
    error: str | None = None


class NtfySender:
    """Publishes to ntfy's JSON endpoint on each user's own server.

    - ``policy``: which addresses a topic URL may reach (public ones only by
      default).
    - ``public_origin`` (the application's own ``https://…``) makes a
      notification's link a click target in the ntfy app; without it the
      message has no link.
    - ``resolve``: the policy's resolver, for tests.

    Redirects are not followed, and the sender's own client ignores the
    host's proxy variables: the policy judged the address that is dialled,
    which a proxy would replace with its own (and a CONNECT to that address
    would lose the name the certificate is checked against). A ``client``
    passed in is used as it is.
    """

    def __init__(
        self,
        policy: OutboundTargetPolicy | None = None,
        *,
        public_origin: str | None = None,
        client: Any = None,
        timeout: float = 10.0,
        resolve: AddressResolver | None = None,
    ) -> None:
        self.policy = policy or OutboundTargetPolicy()
        self.public_origin = public_origin.rstrip("/") if public_origin else None
        self._client = client
        self._timeout = timeout
        self._resolve = resolve

    def _http(self) -> Any:
        if self._client is None:
            import httpx

            self._client = httpx.AsyncClient(
                timeout=self._timeout, follow_redirects=False, trust_env=False
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    def url_problem(self, url: str) -> str | None:
        """Why ``url`` cannot be a topic URL, judged without DNS, or None.
        The sentence names the host at most, never the topic."""

        if len(url) > MAX_NTFY_URL_LENGTH:
            return f"The topic URL must be at most {MAX_NTFY_URL_LENGTH} characters"
        try:
            parts = urlsplit(url)
            parts.port  # noqa: B018  (raises on a malformed port)
        except ValueError:
            return "The topic URL cannot be read"
        scheme = parts.scheme.lower()
        if scheme not in {"http", "https"} or not parts.hostname:
            return "The topic URL must look like https://ntfy.sh/your-topic"
        if parts.username is not None or parts.password is not None:
            return "The topic URL must not carry a user name or password; use the access token"
        if parts.query or parts.fragment:
            return "The topic URL must not have a query or a fragment"
        segments = parts.path.split("/")[1:]
        if not segments or not _TOPIC.fullmatch(segments[-1]):
            return "The topic URL must end in a topic: letters, digits, '-' or '_', up to 64"
        if any(not _SEGMENT.fullmatch(s) or s in {".", ".."} for s in segments[:-1]):
            return "The topic URL's path cannot be read"
        problem = self.policy.url_problem(url)
        if problem is not None:
            return f"The backend may not connect there: {problem}"
        if scheme == "http":
            # Plain http only for an address in a network the operator named
            # (NTFY_ALLOWED_NETWORKS): not a name, whose answer can change, and
            # not a private address let in by allow_private alone.
            address = parse_ip_literal(parts.hostname)
            if address is None or not self.policy.allowed_network_covers(address):
                return (
                    "The topic URL must use https; plain http is only for an IP address "
                    "in a network the operator allowed"
                )
        return None

    async def send(
        self,
        target: NtfyTarget,
        title: str,
        body: str = "",
        *,
        url: str | None = None,
    ) -> NtfyResult:
        import httpx

        problem = self.url_problem(target.url)
        if problem is not None:
            return NtfyResult("failed", problem)
        checked = await self.policy.checked_url(target.url, resolve=self._resolve)
        if checked.problem is not None:
            return NtfyResult("failed", f"The backend may not connect there: {checked.problem}")
        if not checked.addresses:
            return NtfyResult("retry", "ntfy unreachable")
        parts = urlsplit(target.url)
        base, _, topic = parts.path.rpartition("/")
        address = checked.addresses[0]
        literal = f"[{address}]" if address.version == 6 else str(address)
        dialled = urlunsplit((parts.scheme.lower(), f"{literal}:{checked.port}", f"{base}/", "", ""))
        message = (body.strip() or title.strip())[:MAX_MESSAGE_LENGTH]
        payload: dict[str, Any] = {"topic": topic, "title": title, "message": message}
        if url is not None and self.public_origin is not None:
            payload["click"] = f"{self.public_origin}{url}"
        headers = {"Host": parts.netloc.rpartition("@")[2]}
        if target.token:
            headers["Authorization"] = f"Bearer {target.token}"
        try:
            answer = await self._http().post(
                dialled,
                json=payload,
                headers=headers,
                # The certificate is checked against the name, not the address.
                extensions={"sni_hostname": checked.host},
            )
        except httpx.HTTPError:
            return NtfyResult("retry", "ntfy unreachable")
        if 200 <= answer.status_code < 300:
            return NtfyResult("sent")
        if answer.status_code == 429 or answer.status_code >= 500:
            return NtfyResult("retry", f"ntfy answered {answer.status_code}")
        return NtfyResult("failed", f"ntfy refused it ({answer.status_code})")


__all__ = [
    "MAX_NTFY_TOKEN_LENGTH",
    "MAX_NTFY_URL_LENGTH",
    "NTFY_PUBLIC_SERVER",
    "NtfyResult",
    "NtfySender",
    "NtfyTarget",
    "ntfy_origin",
    "ntfy_policy_from_env",
    "ntfy_token_problem",
]
