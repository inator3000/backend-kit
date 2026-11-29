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
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import anyio
import httpx
from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func

from ..outbound_targets import OutboundTargetPolicy
from ..uow import SQLAlchemyUnitOfWork

logger = logging.getLogger(__name__)

PICTURE_TIMEOUT_SECONDS = 5.0
PICTURE_MAX_BYTES = 5 * 1024 * 1024
PICTURE_MAX_REDIRECTS = 3
# The longest URL taken (``OidcIdentityPictureMixin.picture_url``).
PICTURE_URL_MAX_LENGTH = 2048
_REDIRECTS = frozenset({301, 302, 303, 307, 308})


class PictureRefused(Exception):
    """Why a picture was not fetched, in words that name a host at most."""


def has_picture_columns(identity_model: type) -> bool:
    return hasattr(identity_model, "picture_url") and hasattr(identity_model, "picture_sha256")


def _host(url: str) -> str:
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

    async def fetch(self, url: str) -> bytes:
        """The picture's bytes; raises :class:`PictureRefused`."""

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
        checked = await self.policy.checked_url(url)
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
        if answer.status_code != 200:
            raise PictureRefused(f"{host} answered {answer.status_code}")
        kind = answer.headers.get("content-type", "").split(";", 1)[0].strip().lower()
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


def _avatar(data: bytes) -> bytes:
    # Imported here: the photos extra (Pillow) is needed only when a picture comes.
    from ..avatars import make_avatar
    from ..photos import Crop

    return make_avatar(data, Crop(0.0, 0.0, 1.0, 1.0))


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
        )

    async def after_sign_in(
        self, session: AsyncSession, *, user_id: Any, issuer: str, subject: str, picture: str | None
    ) -> None:
        """Never raises: a picture that cannot be had is a warning."""

        if not picture or not self.config.sync_picture:
            return
        try:
            await self._sync(session, user_id, issuer, subject, picture)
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
        if len(picture) > PICTURE_URL_MAX_LENGTH:
            raise PictureRefused(f"{_host(picture)}: the picture URL is too long")
        async with SQLAlchemyUnitOfWork(session) as uow:
            identity, current = await self._state(uow.session, user_id, issuer, subject)
        if identity is None or identity.user_id != user_id:
            return
        if current is not None:
            if current != identity.picture_sha256:
                return  # The user's own picture.
            if identity.picture_url == picture:
                return  # The provider's picture, as it was.
        data = await self.fetcher.fetch(picture)
        try:
            image = await anyio.to_thread.run_sync(_avatar, data)
        except Exception:
            raise PictureRefused(f"{_host(picture)} sent bytes that are not a picture") from None
        from ..photos import sha256

        digest = sha256(image)
        async with SQLAlchemyUnitOfWork(session) as uow:
            if not await self._put_unless_replaced(uow.session, user_id, image, digest, current):
                return  # An upload came in meanwhile: it wins.
            identity_model = self.identity_model
            await uow.session.execute(
                update(identity_model)
                .where(identity_model.issuer == issuer, identity_model.subject == subject)
                .values(picture_url=picture, picture_sha256=digest)
            )
            await uow.commit()

    async def _put_unless_replaced(
        self, session: AsyncSession, user_id: Any, image: bytes, digest: str, expected: str | None
    ) -> bool:
        """Store the picture only while the avatar is still ``expected`` (the
        provider's, or none): one statement, so an upload at the same moment
        is never overwritten."""

        model = self.avatar_model
        dialect = postgresql if session.get_bind().dialect.name == "postgresql" else sqlite
        insert = dialect.insert(model).values(user_id=user_id, image=image, sha256=digest)
        if expected is None:
            statement = insert.on_conflict_do_nothing(index_elements=[model.user_id])
        else:
            statement = insert.on_conflict_do_update(
                index_elements=[model.user_id],
                set_={"image": insert.excluded.image, "sha256": insert.excluded.sha256,
                      "updated_at": func.now()},
                where=model.sha256 == expected,
            )
        await session.execute(statement)
        stored = (
            await session.execute(select(model.sha256).where(model.user_id == user_id))
        ).scalar_one_or_none()
        return stored == digest


__all__ = [
    "PICTURE_MAX_BYTES",
    "PICTURE_MAX_REDIRECTS",
    "PICTURE_TIMEOUT_SECONDS",
    "PictureFetcher",
    "PictureRefused",
    "PictureSync",
    "has_picture_columns",
]
