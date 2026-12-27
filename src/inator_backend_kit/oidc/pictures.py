"""The provider's picture as the account avatar.

At every single sign-on (a sign-in, a registration, a link) whose ID token
has ``picture``, the backend fetches that URL itself and stores it through
the avatar pipeline (:func:`inator_backend_kit.avatars.make_avatar`: decoded
by Pillow, cut square, re-encoded as a WebP without metadata), unless the
account has a picture of its own. Which avatar is the provider's is kept on
the identity (:class:`~inator_backend_kit.oidc_models.OidcIdentityPictureMixin`):
the digest of the avatar made from ``picture_url``. An avatar with any other
digest was uploaded, and is never replaced; once it is deleted, the next
sign-in brings the provider's picture back. The same URL as last time is not
fetched again.

The URL comes from the provider, which is outside this backend's trust, so
it is fetched as any user-supplied URL is: ``https`` only
(``OIDC_PICTURE_ALLOW_HTTP`` for local development), every hop judged by an
:class:`~inator_backend_kit.outbound_targets.OutboundTargetPolicy` (no
loopback, private, link-local or metadata address unless an operator opens a
network with ``OIDC_PICTURE_ALLOWED_NETWORKS``) and dialled at the address
judged, at most ``PICTURE_MAX_REDIRECTS`` redirects, ``picture_timeout_seconds``
in all, at most ``picture_max_bytes`` read, an ``image/*`` answer, without a
cookie, a credential or the host's proxy. Nothing about the picture can fail
a sign-in: a refusal or an error is a warning in the log, which names the
host and never the URL (a provider may sign its picture URLs), and the
previous avatar stays.

What a provider such as Authentik sends besides an ``https`` URL:

- A ``data:`` URI (``data:image/png;base64,...``) is read in place, without
  any connection: only PNG, JPEG, WebP or GIF, base64, within the same size
  cap and decoded the same way. The identity keeps its fingerprint
  (``data:<type>;sha256=<hex>``), not the URI, so an unchanged picture is not
  decoded again.
- SVG (a ``data:image/svg+xml`` URI, or an answer of that type) is never
  stored and counts as no picture: Authentik's generated initials are SVG,
  the account's own initials already show without a picture, and SVG can
  carry script. So does a Gravatar address with no picture behind it: the
  kit asks Gravatar with ``d=404``, so its default image is a 404, not a
  picture. No picture is not a warning; the previous avatar stays, and the
  same URL is not asked again the same day (UTC).
- A GIF (a Gravatar upload may be one) is its first frame.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import logging
import time
import warnings
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import anyio
import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..outbound_targets import AddressResolver, OutboundTargetPolicy
from ..uow import SQLAlchemyUnitOfWork

logger = logging.getLogger(__name__)

PICTURE_TIMEOUT_SECONDS = 5.0
PICTURE_MAX_BYTES = 5 * 1024 * 1024
PICTURE_MAX_REDIRECTS = 3
# The longest URL taken (``OidcIdentityPictureMixin.picture_url``).
PICTURE_URL_MAX_LENGTH = 2048
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
# What a ``data:`` picture may be; SVG is no picture at all (``NoPicture``).
DATA_PICTURE_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
_SVG = "image/svg+xml"
# A GIF is decoded at most this many pixels (its first frame only).
_GIF_MAX_PIXELS = 4096 * 4096


class PictureRefused(Exception):
    """Why a picture was not fetched, in words that name a host at most."""


class NoPicture(Exception):
    """What was sent is no picture to use (SVG, a Gravatar without one):
    like a sign-in without ``picture``, not a failure."""


def _day() -> int:
    return int(time.time() // 86400)


def _no_picture_mark(source: str) -> str:
    """What ``picture_url`` holds after ``source`` answered no picture today."""

    return f"none:{_day()}:{hashlib.sha256(source.encode()).hexdigest()}"


def _is_data(url: str) -> bool:
    return url[:5].lower() == "data:"


def _is_gravatar(url: str) -> bool:
    host = _host(url).lower()
    return host == "gravatar.com" or host.endswith(".gravatar.com")


def gravatar_without_default(url: str) -> str:
    """A Gravatar URL asking for a 404 instead of Gravatar's default image
    (``d=404``, replacing any ``d``/``default``); any other URL as it is."""

    if not _is_gravatar(url):
        return url
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k not in ("d", "default")]
    query.append(("d", "404"))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def read_data_picture(uri: str, max_bytes: int) -> tuple[str, bytes]:
    """The media type and bytes of a ``data:`` picture; raises
    :class:`NoPicture` for SVG and :class:`PictureRefused` for the rest."""

    header, comma, payload = uri[5:].partition(",")
    if not comma:
        raise PictureRefused("a data: picture without data")
    params = [part.strip().lower() for part in header.split(";")]
    kind = params[0] or "text/plain"
    if kind == _SVG:
        raise NoPicture("an SVG picture (generated initials) is not used")
    if kind not in DATA_PICTURE_TYPES:
        raise PictureRefused(f"a data: picture of type {kind[:40]!r} is not taken")
    if "base64" not in params[1:]:
        raise PictureRefused("a data: picture must be base64")
    # Refused before decoding: base64 is 4 characters per 3 bytes.
    if len(payload) > (max_bytes + 2) // 3 * 4:
        raise PictureRefused(f"the data: picture is larger than {max_bytes} bytes")
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        raise PictureRefused("the data: picture is not valid base64") from None
    if len(data) > max_bytes:
        raise PictureRefused(f"the data: picture is larger than {max_bytes} bytes")
    return kind, data


def has_picture_columns(identity_model: type) -> bool:
    return hasattr(identity_model, "picture_url") and hasattr(identity_model, "picture_sha256")


def _host(url: str) -> str:
    if _is_data(url):
        return "a data: URI"
    try:
        return urlsplit(url).hostname or "(no host)"
    except ValueError:
        return "(unreadable URL)"


@dataclass(frozen=True)
class PictureFetcher:
    """GET a picture URL the way a stranger's URL must be fetched."""

    policy: OutboundTargetPolicy
    allow_http: bool = False
    timeout_seconds: float = PICTURE_TIMEOUT_SECONDS
    max_bytes: int = PICTURE_MAX_BYTES
    max_redirects: int = PICTURE_MAX_REDIRECTS
    # The policy's resolver, for tests (a Gravatar name on a local server).
    resolve: AddressResolver | None = None

    async def fetch(self, url: str) -> bytes:
        """The picture's bytes; raises :class:`PictureRefused`, or
        :class:`NoPicture` for an SVG answer or a Gravatar without one."""

        url = gravatar_without_default(url)
        try:
            async with asyncio.timeout(self.timeout_seconds):
                return await self._fetch(url)
        except TimeoutError:
            raise PictureRefused(f"{_host(url)} took longer than {self.timeout_seconds:g} s") from None

    async def _fetch(self, url: str) -> bytes:
        async with httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            timeout=self.timeout_seconds,
            headers={"Accept": "image/*", "User-Agent": "inator-backend-kit"},
        ) as http:
            for _hop in range(self.max_redirects + 1):
                dialled, headers, server_name = await self._target(url)
                try:
                    async with http.stream(
                        "GET", dialled, headers=headers,
                        # The certificate is checked against the name, not the address.
                        extensions={"sni_hostname": server_name},
                    ) as answer:
                        if answer.status_code in _REDIRECTS:
                            location = answer.headers.get("location")
                            if not location:
                                raise PictureRefused(f"{_host(url)} redirected nowhere")
                            url = urljoin(url, location)
                            continue
                        return await self._body(url, answer)
                except httpx.HTTPError as exc:
                    raise PictureRefused(f"{_host(url)}: {type(exc).__name__}") from None
            raise PictureRefused(f"more than {self.max_redirects} redirects")

    async def _target(self, url: str) -> tuple[str, dict[str, str], str]:
        """The URL to dial (at the judged address), its headers and TLS name."""

        try:
            parts = urlsplit(url)
            parts.port  # noqa: B018  (raises on a malformed port)
        except ValueError:
            raise PictureRefused("the picture URL cannot be read") from None
        scheme = parts.scheme.lower()
        host = parts.hostname or "(no host)"
        if scheme != "https" and not (scheme == "http" and self.allow_http):
            raise PictureRefused(f"{host}: the picture URL must use https")
        if parts.username is not None or parts.password is not None:
            raise PictureRefused(f"{host}: the picture URL carries credentials")
        checked = await self.policy.checked_url(url, resolve=self.resolve)
        if checked.problem is not None:
            raise PictureRefused(f"refused: {checked.problem}")
        if not checked.addresses:
            raise PictureRefused(f"{host} does not resolve")
        address = checked.addresses[0]
        literal = f"[{address}]" if address.version == 6 else str(address)
        dialled = urlunsplit((scheme, f"{literal}:{checked.port}", parts.path or "/", parts.query, ""))
        netloc = parts.netloc.rpartition("@")[2]
        return dialled, {"Host": netloc}, checked.host

    async def _body(self, url: str, answer: httpx.Response) -> bytes:
        host = _host(url)
        if answer.status_code == 404 and _is_gravatar(url):
            raise NoPicture("Gravatar has no picture for this account")
        if answer.status_code != 200:
            raise PictureRefused(f"{host} answered {answer.status_code}")
        kind = answer.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if kind == _SVG:
            raise NoPicture(f"{host} sent an SVG picture, which is not used")
        if not kind.startswith("image/"):
            raise PictureRefused(f"{host} sent {kind or 'no type'}, not an image")
        length = answer.headers.get("content-length")
        if length is not None and length.isdigit() and int(length) > self.max_bytes:
            raise PictureRefused(f"{host}: the picture is larger than {self.max_bytes} bytes")
        body = bytearray()
        async for chunk in answer.aiter_bytes():
            body += chunk
            if len(body) > self.max_bytes:
                raise PictureRefused(f"{host}: the picture is larger than {self.max_bytes} bytes")
        return bytes(body)


def _first_gif_frame(data: bytes) -> bytes:
    """A GIF's first frame as a PNG (the avatar decoder takes no GIF);
    anything else as it is."""

    if not data.startswith((b"GIF87a", b"GIF89a")):
        return data
    from io import BytesIO

    from PIL import Image

    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(BytesIO(data), formats=["GIF"]) as image:
            width, height = image.size
            if width * height > _GIF_MAX_PIXELS:
                raise ValueError("the GIF is too large")
            frame = image.convert("RGBA")
    out = BytesIO()
    frame.save(out, "PNG")
    return out.getvalue()


def _avatar(data: bytes) -> bytes:
    # Imported here: the photos extra (Pillow) is needed only when a picture comes.
    from ..avatars import make_avatar
    from ..photos import Crop, on_decode_thread

    # A GIF is decoded here, before the avatar decoder: in the same turn and
    # on the same thread as every other picture.
    frame = on_decode_thread(_first_gif_frame)(data)
    return make_avatar(frame, Crop(0.0, 0.0, 1.0, 1.0))


@dataclass(frozen=True)
class PictureSync:
    """Brings an identity's ``picture`` into its account's avatar.

    ``config`` is the application's ``OidcConfig``, read at each sign-in as
    the provider is: ``sync_picture`` and the ``picture_*`` settings.
    """

    avatar_model: type
    config: Any

    @property
    def identity_model(self) -> type:
        return self.config.identity_model

    @property
    def fetcher(self) -> PictureFetcher:
        cfg = self.config
        return PictureFetcher(
            policy=cfg.picture_policy,
            allow_http=cfg.picture_allow_http,
            timeout_seconds=cfg.picture_timeout_seconds,
            max_bytes=cfg.picture_max_bytes,
            resolve=getattr(cfg, "picture_resolve", None),
        )

    async def after_sign_in(
        self, session: AsyncSession, *, user_id: Any, issuer: str, subject: str, picture: str | None
    ) -> None:
        """Never raises: a picture that cannot be had is a warning."""

        if not picture or not self.config.sync_picture:
            return
        try:
            await self._sync(session, user_id, issuer, subject, picture)
        except NoPicture as exc:
            logger.info("SSO picture skipped: %s", exc)
        except PictureRefused as exc:
            logger.warning("SSO picture not used: %s", exc)
        except Exception as exc:  # noqa: BLE001  (a picture never fails a sign-in)
            logger.warning("SSO picture not used (%s): %s", _host(picture), type(exc).__name__)

    async def _state(
        self, session: AsyncSession, user_id: Any, issuer: str, subject: str
    ) -> tuple[Any, str | None]:
        """The identity row and the account's avatar digest (None without one)."""

        identity_model, avatar_model = self.identity_model, self.avatar_model
        # Columns, not the mapped row: the unit of work's end expires it.
        identity = (
            await session.execute(
                select(
                    identity_model.user_id,
                    identity_model.picture_url,
                    identity_model.picture_sha256,
                ).where(identity_model.issuer == issuer, identity_model.subject == subject)
            )
        ).one_or_none()
        current = (
            await session.execute(
                select(avatar_model.sha256).where(avatar_model.user_id == user_id)
            )
        ).scalar_one_or_none()
        return identity, current

    async def _sync(
        self, session: AsyncSession, user_id: Any, issuer: str, subject: str, picture: str
    ) -> None:
        inline: bytes | None = None
        if _is_data(picture):
            kind, inline = read_data_picture(picture, self.config.picture_max_bytes)
            # The URI can be far longer than the column: its fingerprint stands for it.
            source = f"data:{kind};sha256={hashlib.sha256(inline).hexdigest()}"
        elif len(picture) > PICTURE_URL_MAX_LENGTH:
            raise PictureRefused(f"{_host(picture)}: the picture URL is too long")
        else:
            source = picture
        async with SQLAlchemyUnitOfWork(session) as uow:
            identity, current = await self._state(uow.session, user_id, issuer, subject)
        if identity is None or identity.user_id != user_id:
            return
        if current is not None:
            if current != identity.picture_sha256:
                return  # The user's own picture.
            if identity.picture_url == source:
                return  # The provider's picture, as it was.
        if identity.picture_url == _no_picture_mark(source):
            return  # Asked today: there is no picture behind this URL.
        try:
            data = inline if inline is not None else await self.fetcher.fetch(picture)
        except NoPicture:
            # Remembered for the day, so an account without a Gravatar does
            # not wait for Gravatar at every sign-in; picture_sha256 stays,
            # so a provider avatar already shown is still the provider's.
            async with SQLAlchemyUnitOfWork(session) as uow:
                identity_model = self.identity_model
                await uow.session.execute(
                    update(identity_model)
                    .where(identity_model.issuer == issuer, identity_model.subject == subject)
                    .values(picture_url=_no_picture_mark(source))
                )
                await uow.commit()
            raise
        try:
            image = await anyio.to_thread.run_sync(_avatar, data)
        except Exception:
            raise PictureRefused(f"{_host(picture)} sent bytes that are not a picture") from None
        # Imported here, as in _avatar: the photos extra.
        from ..avatars import SQLAvatars
        from ..photos import sha256

        digest = sha256(image)
        async with SQLAlchemyUnitOfWork(session) as uow:
            # Only over the avatar seen before the fetch (the provider's, or
            # none): an upload that came in meanwhile wins.
            avatars = SQLAvatars(uow.session, self.avatar_model)
            if not await avatars.put(user_id, image, digest, only_while=current):
                return
            identity_model = self.identity_model
            await uow.session.execute(
                update(identity_model)
                .where(identity_model.issuer == issuer, identity_model.subject == subject)
                .values(picture_url=source, picture_sha256=digest)
            )
            await uow.commit()


__all__ = [
    "PICTURE_MAX_BYTES",
    "PICTURE_MAX_REDIRECTS",
    "PICTURE_TIMEOUT_SECONDS",
    "DATA_PICTURE_TYPES",
    "NoPicture",
    "gravatar_without_default",
    "read_data_picture",
    "PictureFetcher",
    "PictureRefused",
    "PictureSync",
    "has_picture_columns",
]
