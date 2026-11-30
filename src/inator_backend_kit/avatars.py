"""Account avatars: one square picture per account, kept in the database.

Needs the ``photos`` extra (Pillow). An upload is decoded by
:class:`~inator_backend_kit.photos.PhotoDecoder` (its memory budget, its
refused formats), cut to a square on the upright image and re-encoded as a
``AVATAR_EDGE`` WebP without any metadata: the bytes the client sent are
never stored, so EXIF, GPS, colour profiles and anything hidden in the file
are gone. The type is the decoder's judgement of the bytes, never the
``Content-Type`` or the file name.

The picture lives in the database, one row per account
(:class:`UUIDv7UserAvatarMixin` / :class:`IntegerUserAvatarMixin`): it is a
few kilobytes, most applications have no file volume, and the row commits
with the upload, so there is nothing to reconcile. It is a table of its own
so the user row every request loads does not carry it. The application owns
the mapped class and its migration, as with the kit's other mixins::

    class UserAvatar(UUIDv7UserAvatarMixin, Base):
        __tablename__ = "user_avatars"

    app.include_router(
        create_avatar_router(AvatarRouterConfig(
            model=UserAvatar, get_db=get_db, get_current_user=get_current_user,
        )),
        prefix="/api",
    )

``PUT /auth/avatar`` sets the caller's picture, ``DELETE /auth/avatar``
removes it, and ``GET /avatars/{user id}/{version}`` serves it to a signed-in
account ``can_view`` admits. The version is the start of the picture's
SHA-256, so the URL changes with the picture and can be cached for good; an
old URL answers 404. :func:`avatar_me_extra` adds ``avatar`` (that URL, or
``null``) to ``/auth/me``, and with the application's ``OidcConfig`` where
it came from (``avatar_source``: ``sso`` or ``upload``); :func:`avatar_urls` gives the URLs of many
accounts at once (a members list) without loading their pictures.
"""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, create_model
from sqlalchemy import delete, func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from .api_models import StrictResponseModel
from .dependency_error_responses import (
    DependencyErrorResponse,
    declare_dependency_error_responses,
)
from .avatar_models import (
    AVATAR_MAX_STORED_BYTES,
    IntegerUserAvatarMixin,
    UUIDv7UserAvatarMixin,
)
from .photos import Crop, PhotoDecoder, sha256
from .rate_limit import RATE_LIMITED, SlidingWindowRateLimiter
from .request_body_limits import MiB, read_multipart_form, request_body_limit
from .uow import SQLAlchemyUnitOfWork

if TYPE_CHECKING:
    from .oidc.config import OidcConfig

AVATAR_EDGE = 256
AVATAR_TYPE = "image/webp"
AVATAR_QUALITY = 85
# The largest upload taken (refused at the ASGI boundary above it); the
# largest stored picture is ``avatar_models.AVATAR_MAX_STORED_BYTES``.
AVATAR_MAX_UPLOAD_BYTES = 10 * MiB
# The smallest crop side, in pixels of the upright upload.
AVATAR_MIN_CROP_PIXELS = 32
AVATAR_VERSION_LENGTH = 16
AVATAR_UPLOADS_PER_MINUTE = 20

AVATAR_NOT_FOUND = "avatar.not_found"
AVATAR_UNSUPPORTED_TYPE = "avatar.unsupported_type"
AVATAR_INVALID_CROP = "avatar.invalid_crop"
AVATAR_MALFORMED = "avatar.malformed"

_SERVED_HEADERS = {
    "Cache-Control": "private, max-age=31536000, immutable",
    "Content-Disposition": "inline",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "X-Content-Type-Options": "nosniff",
}


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {"code": code, "message": message})


def _unsupported() -> HTTPException:
    return _error(
        422, AVATAR_UNSUPPORTED_TYPE, "The picture must be a JPEG, PNG, WebP or AVIF image"
    )


def _invalid_crop() -> HTTPException:
    return _error(
        422, AVATAR_INVALID_CROP, "The crop must be a square inside the picture"
    )


def _malformed() -> HTTPException:
    return _error(
        422, AVATAR_MALFORMED, "Send the picture as multipart/form-data: file, crop_x, crop_y, crop_w, crop_h"
    )


def _not_found() -> HTTPException:
    return _error(404, AVATAR_NOT_FOUND, "No such avatar")


DECODER = PhotoDecoder(
    refuse=_unsupported, portrait_edge=AVATAR_EDGE, portrait_quality=AVATAR_QUALITY
)


# -- the table ------------------------------------------------------------------


# The mixins (``UUIDv7UserAvatarMixin``, ``IntegerUserAvatarMixin``) live in
# ``avatar_models``, which loads no transport; imported above.


# -- URLs -----------------------------------------------------------------------


def avatar_version(digest: str) -> str:
    return digest[:AVATAR_VERSION_LENGTH]


def avatar_url(user_id: Any, digest: str, *, prefix: str = "/api") -> str:
    """Where the picture with SHA-256 ``digest`` of ``user_id`` is served."""

    return f"{prefix}/avatars/{user_id}/{avatar_version(digest)}"


async def avatar_urls(
    db: AsyncSession, model: type, user_ids: Iterable[Any], *, prefix: str = "/api"
) -> dict[Any, str]:
    """The avatar URL of each of ``user_ids`` that has one (the pictures
    themselves are not read)."""

    digests = await SQLAvatars(db, model).digests(user_ids)
    return {user_id: avatar_url(user_id, digest, prefix=prefix) for user_id, digest in digests.items()}


class AvatarOut(StrictResponseModel):
    # ``/api/avatars/<user id>/<version>``, or null without a picture.
    avatar: str | None


class AvatarSourceOut(AvatarOut):
    # ``sso`` while the picture is the sign-in provider's and the next
    # sign-in would bring it back if it were removed; ``upload`` for the
    # account's own; null without a picture.
    avatar_source: Literal["upload", "sso"] | None
    # The provider's sign-in button label (``OIDC_BUTTON_LABEL``) while the
    # picture is the provider's; null otherwise, or with no provider set.
    avatar_sso_label: str | None


async def avatar_source(
    db: AsyncSession, model: type, oidc: OidcConfig, user_id: Any
) -> tuple[Literal["upload", "sso"] | None, str | None]:
    """Whether ``user_id``'s picture is the sign-in provider's, which the
    next sign-in would bring back if it were removed: ``("sso", <the
    provider's button label>)``; ``("upload", None)`` for the account's own
    picture, whose removal sticks; ``(None, None)`` without a picture.

    The picture is the provider's while its SHA-256 is the one an identity
    of this account, of the configured provider, recorded for it
    (``OidcIdentityPictureMixin``), the provider is enabled and
    ``sync_picture`` is on. A picture the provider once sent, with the sync
    off or the provider switched off, counts as the account's own."""

    digest = (await SQLAvatars(db, model).digests([user_id])).get(user_id)
    if digest is None:
        return None, None
    from .oidc.pictures import has_picture_columns  # the oidc extra, given ``oidc``

    provider = oidc.enabled_provider()
    identity = oidc.identity_model
    if provider is None or not oidc.sync_picture or not has_picture_columns(identity):
        return "upload", None
    found = (
        await db.execute(
            select(identity.id)
            .where(
                identity.user_id == user_id,
                identity.picture_sha256 == digest,
                # A sign-in finds its identity by issuer and subject.
                identity.issuer == provider.issuer,
            )
            .limit(1)
        )
    ).first()
    return ("sso", provider.label) if found is not None else ("upload", None)


def avatar_me_extra(
    model: type,
    inner: Callable[[Any, Any], Awaitable[dict[str, Any]]] | None = None,
    *,
    prefix: str = "/api",
    oidc: OidcConfig | None = None,
) -> Callable[[Any, Any], Awaitable[dict[str, Any]]]:
    """An ``AuthConfig.me_extra_fn`` that adds ``avatar`` to ``/auth/me``,
    after ``inner``'s own fields (e.g. the workspaces).

    With ``oidc`` (the application's ``OidcConfig``) it also adds
    ``avatar_source`` and ``avatar_sso_label`` (:func:`avatar_source`):
    ``"sso"`` and the provider's button label while the picture is the
    provider's and would come back at the next sign-in if removed, so the
    account page can mark it and not offer to remove it."""

    async def me_extra(user: Any, db: AsyncSession) -> dict[str, Any]:
        result = dict(await inner(user, db)) if inner is not None else {}
        urls = await avatar_urls(db, model, [user.id], prefix=prefix)
        result["avatar"] = urls.get(user.id)
        if oidc is not None:
            result["avatar_source"], result["avatar_sso_label"] = (
                await avatar_source(db, model, oidc, user.id)
                if result["avatar"] is not None
                else (None, None)
            )
        return result

    own_model: type[BaseModel] = AvatarSourceOut if oidc is not None else AvatarOut
    inner_model: type[BaseModel] | None = getattr(inner, "__inator_response_model__", None)
    me_extra.__inator_response_model__ = (  # type: ignore[attr-defined]
        create_model("AvatarMeOut", __base__=(inner_model, own_model))
        if inner_model is not None
        else own_model
    )
    return me_extra


# -- the picture ----------------------------------------------------------------


def square_crop(crop: Crop, width: int, height: int) -> Crop:
    """``crop`` (fractions of the upright ``width`` x ``height`` image) made
    square in pixels, around its own centre: the side is its shorter one, so
    a sent rectangle is never stretched. Refused outside the image, below
    ``AVATAR_MIN_CROP_PIXELS`` or when not finite."""

    values = (crop.x, crop.y, crop.w, crop.h)
    if not all(math.isfinite(value) for value in values):
        raise _invalid_crop()
    slack = 1e-6
    if (
        crop.x < -slack
        or crop.y < -slack
        or crop.w <= 0
        or crop.h <= 0
        or crop.x + crop.w > 1 + slack
        or crop.y + crop.h > 1 + slack
    ):
        raise _invalid_crop()
    side = min(crop.w * width, crop.h * height)
    if side < AVATAR_MIN_CROP_PIXELS:
        raise _invalid_crop()
    centre_x = (crop.x + crop.w / 2) * width
    centre_y = (crop.y + crop.h / 2) * height
    left = min(max(centre_x - side / 2, 0), width - side)
    top = min(max(centre_y - side / 2, 0), height - side)
    return Crop(left / width, top / height, side / width, side / height)


def make_avatar(data: bytes, crop: Crop) -> bytes:
    """The stored picture: ``crop`` of the upright upload, made square, as an
    ``AVATAR_EDGE`` WebP without metadata."""

    # The decoder refuses a crop that is not finite as a picture it does
    # not take; this is a crop the client got wrong.
    if not all(math.isfinite(value) for value in (crop.x, crop.y, crop.w, crop.h)):
        raise _invalid_crop()
    return DECODER.portrait(data, crop, fit=square_crop)


# -- storage and commands ------------------------------------------------------


# ``SQLAvatars.put(only_while=ALWAYS)``: replace whatever picture there is.
ALWAYS = object()


@dataclass(frozen=True)
class StoredAvatar:
    image: bytes
    sha256: str


class SQLAvatars:
    """The avatar table in one session. Nothing here commits: the command
    that entered the unit of work does. ``key`` is the column a picture
    belongs by: ``user_id`` (an account's), ``workspace_id`` (a
    workspace's, :mod:`inator_backend_kit.workspace_avatars`); the methods'
    ``user_id`` is then the workspace's id."""

    def __init__(self, session: AsyncSession, model: type, *, key: str = "user_id") -> None:
        self._db = session
        self._model = model
        self._key = getattr(model, key)
        self._key_name = key

    async def put(
        self,
        user_id: Any,
        image: bytes,
        digest: str,
        *,
        only_while: str | None | object = ALWAYS,
    ) -> bool:
        """The owner's picture from now on: one statement, so two first
        uploads at once leave one row instead of a primary-key error.

        ``only_while`` makes it conditional, in the same statement: a digest
        replaces only the picture that still has it; None stores only when
        the owner has none. Returns whether the owner's picture is now
        ``digest``."""

        model = self._model
        dialect = postgresql if self._db.get_bind().dialect.name == "postgresql" else sqlite
        insert = dialect.insert(model).values({self._key_name: user_id, "image": image, "sha256": digest})
        if only_while is None:
            statement = insert.on_conflict_do_nothing(index_elements=[self._key])
        else:
            statement = insert.on_conflict_do_update(
                index_elements=[self._key],
                set_={"image": insert.excluded.image, "sha256": insert.excluded.sha256, "updated_at": func.now()},
                where=None if only_while is ALWAYS else model.sha256 == only_while,
            )
        await self._db.execute(statement)
        if only_while is ALWAYS:
            return True
        stored = (
            await self._db.execute(select(model.sha256).where(self._key == user_id))
        ).scalar_one_or_none()
        return stored == digest

    async def remove(self, user_id: Any) -> None:
        await self._db.execute(delete(self._model).where(self._key == user_id))

    async def picture(self, user_id: Any) -> StoredAvatar | None:
        model = self._model
        row = (
            await self._db.execute(select(model.image, model.sha256).where(self._key == user_id))
        ).one_or_none()
        return StoredAvatar(row.image, row.sha256) if row is not None else None

    async def digests(self, user_ids: Iterable[Any]) -> dict[Any, str]:
        ids = list(dict.fromkeys(user_ids))
        if not ids:
            return {}
        model = self._model
        rows = await self._db.execute(select(self._key, model.sha256).where(self._key.in_(ids)))
        return {key: digest for key, digest in rows.all()}


class AvatarService:
    """The avatar commands and the one query, each in its own unit of work
    on the request's session. The picture is made (decoded, cut, re-encoded)
    before a command starts, so no transaction waits on it."""

    def __init__(
        self,
        session: AsyncSession,
        model: type,
        can_view: Callable[[AsyncSession, Any, Any], Awaitable[bool]],
    ) -> None:
        self._session = session
        self._model = model
        self._can_view = can_view

    async def set(self, user_id: Any, image: bytes) -> str:
        """Store ``image`` (from :func:`make_avatar`); returns its SHA-256."""

        digest = sha256(image)
        async with SQLAlchemyUnitOfWork(self._session) as uow:
            await SQLAvatars(uow.session, self._model).put(user_id, image, digest)
            await uow.commit()
        return digest

    async def remove(self, user_id: Any) -> None:
        async with SQLAlchemyUnitOfWork(self._session) as uow:
            await SQLAvatars(uow.session, self._model).remove(user_id)
            await uow.commit()

    async def served(self, viewer: Any, owner_id: Any, version: str) -> StoredAvatar | None:
        """``owner_id``'s picture at ``version`` for ``viewer``; ``None`` when
        there is none, the version is old, or ``viewer`` may not see it (the
        three look the same)."""

        async with SQLAlchemyUnitOfWork(self._session) as uow:
            if owner_id != viewer.id and not await self._can_view(uow.session, viewer, owner_id):
                return None
            stored = await SQLAvatars(uow.session, self._model).picture(owner_id)
        if stored is None or avatar_version(stored.sha256) != version:
            return None
        return stored


# -- routes ---------------------------------------------------------------------


async def _anyone_signed_in(db: AsyncSession, viewer: Any, owner_id: Any) -> bool:
    return True


@dataclass(frozen=True)
class AvatarRouterConfig:
    """Glue between the avatar routes and one application.

    ``model`` is the application's avatar class, ``get_db`` and
    ``get_current_user`` its FastAPI dependencies. ``can_view(db, viewer,
    owner_id)`` decides who sees whose picture besides its owner (any signed-in
    account by default; an application with workspaces admits those who share
    one). ``user_id_type`` parses the path's user id (``UUID`` or ``int``).
    ``prefix`` is where the application mounts the router, for the URLs.
    """

    model: type
    get_db: Callable[..., Any]
    get_current_user: Callable[..., Any]
    can_view: Callable[[AsyncSession, Any, Any], Awaitable[bool]] = _anyone_signed_in
    user_id_type: type = UUID
    prefix: str = "/api"
    uploads_per_minute: int = AVATAR_UPLOADS_PER_MINUTE


_UPLOAD_REFUSED = DependencyErrorResponse(
    422,
    "Not a JPEG, PNG, WebP or AVIF picture, a crop outside it, or a malformed form",
    codes=(AVATAR_UNSUPPORTED_TYPE, AVATAR_INVALID_CROP, AVATAR_MALFORMED),
)
_NOT_FOUND = DependencyErrorResponse(404, "No such avatar", codes=(AVATAR_NOT_FOUND,))


def _number(form: Mapping[str, Any], name: str) -> float:
    value = form.get(name)
    if not isinstance(value, str):
        raise _malformed()
    try:
        return float(value)
    except ValueError as error:
        raise _malformed() from error


async def _read_upload(form: Mapping[str, Any]) -> bytes:
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        raise _malformed()
    return await upload.read()


def create_avatar_router(cfg: AvatarRouterConfig) -> APIRouter:
    router = APIRouter(tags=["avatars"])
    current_user = Depends(cfg.get_current_user)
    database = Depends(cfg.get_db)
    model = cfg.model
    limiter = SlidingWindowRateLimiter(
        limit=cfg.uploads_per_minute,
        detail="Too many avatar uploads; retry after the Retry-After delay",
    )

    @router.put("/auth/avatar", response_model=AvatarOut)
    @request_body_limit(AVATAR_MAX_UPLOAD_BYTES)
    async def set_avatar(
        request: Request, user: Any = current_user, db: AsyncSession = database
    ) -> dict[str, str]:
        limiter.check(request)
        form = await read_multipart_form(
            request, malformed=_malformed, max_files=1, max_fields=8,
            max_part_size=64,
        )
        try:
            crop = Crop(*(_number(form, f"crop_{side}") for side in "xywh"))
            data = await _read_upload(form)
        finally:
            await form.close()
        image = await anyio.to_thread.run_sync(make_avatar, data, crop)
        digest = await AvatarService(db, model, cfg.can_view).set(user.id, image)
        return {"avatar": avatar_url(user.id, digest, prefix=cfg.prefix)}

    @router.delete("/auth/avatar", status_code=204, response_class=Response)
    async def remove_avatar(user: Any = current_user, db: AsyncSession = database) -> Response:
        await AvatarService(db, model, cfg.can_view).remove(user.id)
        return Response(status_code=204)

    @router.get(
        "/avatars/{user_id}/{version}",
        response_class=Response,
        responses={
            200: {
                "description": "The picture, a square WebP",
                "content": {AVATAR_TYPE: {"schema": {"type": "string", "format": "binary"}}},
            }
        },
    )
    async def get_avatar(
        user_id: str, version: str, user: Any = current_user, db: AsyncSession = database
    ) -> Response:
        try:
            owner_id = cfg.user_id_type(user_id)
        except (TypeError, ValueError) as error:
            raise _not_found() from error
        stored = await AvatarService(db, model, cfg.can_view).served(user, owner_id, version)
        if stored is None:
            raise _not_found()
        return Response(
            stored.image,
            media_type=AVATAR_TYPE,
            headers={**_SERVED_HEADERS, "ETag": f'"{avatar_version(stored.sha256)}"'},
        )

    declare_dependency_error_responses(set_avatar, _UPLOAD_REFUSED, RATE_LIMITED)
    declare_dependency_error_responses(get_avatar, _NOT_FOUND)
    return router


__all__ = [
    "AVATAR_EDGE",
    "AVATAR_INVALID_CROP",
    "AVATAR_MALFORMED",
    "AVATAR_MAX_STORED_BYTES",
    "AVATAR_MAX_UPLOAD_BYTES",
    "AVATAR_MIN_CROP_PIXELS",
    "AVATAR_NOT_FOUND",
    "AVATAR_TYPE",
    "AVATAR_UNSUPPORTED_TYPE",
    "AvatarOut",
    "AvatarSourceOut",
    "AvatarRouterConfig",
    "AvatarService",
    "IntegerUserAvatarMixin",
    "SQLAvatars",
    "StoredAvatar",
    "UUIDv7UserAvatarMixin",
    "avatar_me_extra",
    "avatar_source",
    "avatar_url",
    "avatar_urls",
    "avatar_version",
    "create_avatar_router",
    "make_avatar",
    "square_crop",
]
