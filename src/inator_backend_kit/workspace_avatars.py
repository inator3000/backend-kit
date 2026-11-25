"""Workspace avatars: one square picture per workspace, kept in the database.

The workspace twin of :mod:`inator_backend_kit.avatars` (the ``photos``
extra): the same decoding, square crop and ``AVATAR_EDGE`` WebP without
metadata, the same limits and refusals. What differs is whose word decides:
a workspace's owners and editors change and remove its picture, every member
sees it, and to anyone else the workspace does not exist.

The application owns the mapped class and its migration::

    class WorkspaceAvatar(WorkspaceAvatarMixin, Base):
        __tablename__ = "workspace_avatars"

    app.include_router(
        create_workspace_avatar_router(WorkspaceAvatarRouterConfig(
            model=WorkspaceAvatar, workspaces=jwt_workspace_config,
        )),
        prefix="/api",
    )

``PUT /workspaces/{id}/avatar`` sets the picture (multipart: ``file``,
``crop_x/y/w/h``), ``DELETE /workspaces/{id}/avatar`` removes it, and ``GET
/workspaces/{id}/avatar/{version}`` serves it to a member. The version is the
start of the picture's SHA-256, so the URL changes with the picture and is
cached for good; an old URL answers 404. A viewer's change is refused with
``403 workspace_read_only``; a workspace the caller is not a member of, or
that does not exist, is ``404 workspace_not_found`` for a change and ``404
avatar.not_found`` for the picture. An API token acts only on the workspace
it is bound to (``403 workspace_mismatch``), as everywhere else.

With ``avatar_model`` on the ``WorkspaceConfig`` (or
``workspace_avatar_model=`` on ``create_workspace_dependency_bundle``),
``/auth/me`` and ``GET /workspaces`` give each workspace its ``avatar`` URL;
:func:`workspace_avatar_urls` gives them for an application's own lists.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Any, ClassVar
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, declared_attr

from .avatars import (
    AVATAR_MAX_UPLOAD_BYTES,
    AVATAR_NOT_FOUND,
    AVATAR_TYPE,
    AVATAR_UPLOADS_PER_MINUTE,
    _SERVED_HEADERS,
    _UPLOAD_REFUSED,
    AvatarOut,
    SQLAvatars,
    StoredAvatar,
    _malformed,
    _not_found,
    _number,
    _read_upload,
    _UserAvatarFieldsMixin,
    avatar_version,
    make_avatar,
)
from .dependency_error_responses import DependencyErrorResponse, declare_dependency_error_responses
from .ids import InvalidEntityId, entity_id_parser_for_model
from .models import uuid7_foreign_key
from .photos import Crop, sha256
from .rate_limit import RATE_LIMITED, SlidingWindowRateLimiter
from .request_auth import get_request_auth_context
from .request_body_limits import read_multipart_form, request_body_limit
from .uow import SQLAlchemyUnitOfWork
from .workspaces import WRITE_WORKSPACE_ROLES, WorkspaceConfig, WorkspaceRole

# -- the table ------------------------------------------------------------------


class WorkspaceAvatarMixin(_UserAvatarFieldsMixin):
    """The picture of a workspace: one row per workspace, gone with it."""

    __workspace_table__: ClassVar[str] = "workspaces"

    @declared_attr
    def workspace_id(cls) -> Mapped[UUID]:
        return uuid7_foreign_key(
            f"{cls.__workspace_table__}.id", ondelete="CASCADE", primary_key=True
        )


# -- URLs -----------------------------------------------------------------------


def workspace_avatar_url(workspace_id: Any, digest: str, *, prefix: str = "/api") -> str:
    """Where the picture with SHA-256 ``digest`` of ``workspace_id`` is served."""

    return f"{prefix}/workspaces/{workspace_id}/avatar/{avatar_version(digest)}"


def _pictures(db: AsyncSession, model: type) -> SQLAvatars:
    return SQLAvatars(db, model, key="workspace_id")


async def workspace_avatar_urls(
    db: AsyncSession, model: type, workspace_ids: Iterable[Any], *, prefix: str = "/api"
) -> dict[Any, str]:
    """The avatar URL of each of ``workspace_ids`` that has one (the pictures
    themselves are not read)."""

    digests = await _pictures(db, model).digests(workspace_ids)
    return {
        workspace_id: workspace_avatar_url(workspace_id, digest, prefix=prefix)
        for workspace_id, digest in digests.items()
    }


# -- refusals -------------------------------------------------------------------


def _workspace_error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {"code": code, "message": message})


def _workspace_not_found() -> HTTPException:
    return _workspace_error(404, "workspace_not_found", "Workspace not found")


def _role_invalid() -> HTTPException:
    # As ``WorkspaceContext.role`` answers a membership role the kit does not know.
    return _workspace_error(
        403, "workspace_role_invalid", "Workspace membership role is invalid"
    )


def _read_only() -> HTTPException:
    return _workspace_error(
        403, "workspace_read_only", "Workspace role does not permit this operation"
    )


# -- commands -------------------------------------------------------------------


class WorkspaceAvatarService:
    """The picture commands and the one query, each in its own unit of work
    on the request's session. A change re-reads the caller's role in its own
    transaction (locked against a concurrent change on PostgreSQL), so a
    member demoted meanwhile cannot write."""

    def __init__(
        self,
        session: AsyncSession,
        model: type,
        membership_model: type,
        write_roles: Collection[WorkspaceRole],
    ) -> None:
        self._session = session
        self._model = model
        self._membership = membership_model
        self._write_roles = frozenset(write_roles)

    async def _role(self, db: AsyncSession, workspace_id: Any, user_id: Any, *, lock: bool) -> str | None:
        M = self._membership
        query = select(M.role).where(M.workspace_id == workspace_id, M.user_id == user_id)
        if lock:
            query = query.with_for_update(read=True)
        return (await db.execute(query)).scalar_one_or_none()

    def _require_writer(self, role: str | None) -> None:
        if role is None:
            raise _workspace_not_found()
        try:
            known = WorkspaceRole(role)
        except ValueError as error:
            raise _role_invalid() from error
        if known not in self._write_roles:
            raise _read_only()

    async def check_writer(self, workspace_id: Any, user_id: Any) -> None:
        """Refuse a caller who may not change the picture, before the upload
        is read and decoded."""

        async with SQLAlchemyUnitOfWork(self._session) as uow:
            self._require_writer(await self._role(uow.session, workspace_id, user_id, lock=False))

    async def set(self, workspace_id: Any, user_id: Any, image: bytes) -> str:
        """Store ``image`` (from :func:`make_avatar`); returns its SHA-256."""

        digest = sha256(image)
        async with SQLAlchemyUnitOfWork(self._session) as uow:
            self._require_writer(await self._role(uow.session, workspace_id, user_id, lock=True))
            await _pictures(uow.session, self._model).put(workspace_id, image, digest)
            await uow.commit()
        return digest

    async def remove(self, workspace_id: Any, user_id: Any) -> None:
        async with SQLAlchemyUnitOfWork(self._session) as uow:
            self._require_writer(await self._role(uow.session, workspace_id, user_id, lock=True))
            await _pictures(uow.session, self._model).remove(workspace_id)
            await uow.commit()

    async def served(self, workspace_id: Any, user_id: Any, version: str) -> StoredAvatar | None:
        """The picture at ``version`` for a member; ``None`` when there is
        none, the version is old, or the caller is no member (the three look
        the same)."""

        async with SQLAlchemyUnitOfWork(self._session) as uow:
            if await self._role(uow.session, workspace_id, user_id, lock=False) is None:
                return None
            stored = await _pictures(uow.session, self._model).picture(workspace_id)
        if stored is None or avatar_version(stored.sha256) != version:
            return None
        return stored


# -- routes ---------------------------------------------------------------------


@dataclass(frozen=True)
class WorkspaceAvatarRouterConfig:
    """Glue between the workspace picture routes and one application.

    ``model`` is the application's picture class; ``workspaces`` its
    ``WorkspaceConfig`` (the bundle's ``jwt_config`` for routes a browser
    session uses), which gives the workspace and membership tables, the
    database and the signed-in user. ``write_roles`` may change the picture
    (owners and editors). ``prefix`` is where the application mounts the
    router, for the URLs.
    """

    model: type
    workspaces: WorkspaceConfig
    write_roles: Collection[WorkspaceRole | str] = WRITE_WORKSPACE_ROLES
    prefix: str = "/api"
    uploads_per_minute: int = AVATAR_UPLOADS_PER_MINUTE


_CHANGE_REFUSALS = (
    DependencyErrorResponse(
        401,
        "The API token is not bound to a workspace",
        codes=("api_token_workspace_missing",),
    ),
    DependencyErrorResponse(
        403,
        "The caller is a viewer of the workspace (or holds a role the kit does not know), "
        "or the API token is bound to another workspace",
        codes=("workspace_read_only", "workspace_role_invalid", "workspace_mismatch"),
    ),
    DependencyErrorResponse(
        404,
        "The workspace does not exist or the caller is not a member of it",
        codes=("workspace_not_found",),
    ),
)
_SERVED_REFUSALS = (
    DependencyErrorResponse(
        401,
        "The API token is not bound to a workspace",
        codes=("api_token_workspace_missing",),
    ),
    DependencyErrorResponse(
        403,
        "The API token is bound to another workspace",
        codes=("workspace_mismatch",),
    ),
    DependencyErrorResponse(404, "No such avatar", codes=(AVATAR_NOT_FOUND,)),
)


def create_workspace_avatar_router(cfg: WorkspaceAvatarRouterConfig) -> APIRouter:
    router = APIRouter(tags=["workspaces"])
    workspaces = cfg.workspaces
    current_user = Depends(workspaces.get_current_user)
    database = Depends(workspaces.get_db)
    parse_id = entity_id_parser_for_model(workspaces.workspace_model, workspaces.workspace_id_parser)
    write_roles = frozenset(WorkspaceRole(role) for role in cfg.write_roles)
    if not write_roles:
        raise ValueError("At least one write workspace role is required")
    limiter = SlidingWindowRateLimiter(
        limit=cfg.uploads_per_minute,
        detail="Too many avatar uploads; retry after the Retry-After delay",
    )

    def service(db: AsyncSession) -> WorkspaceAvatarService:
        return WorkspaceAvatarService(db, cfg.model, workspaces.membership_model, write_roles)

    def workspace_of(request: Request, raw: str, missing: HTTPException) -> Any:
        try:
            workspace_id = parse_id(raw)
        except (InvalidEntityId, TypeError, ValueError) as error:
            raise missing from error
        # An API token acts inside the one workspace it is bound to.
        auth = get_request_auth_context(request)
        if auth is not None and auth.kind == "api_token":
            bound = getattr(auth.api_token, "workspace_id", None)
            if bound is None:
                raise _workspace_error(
                    401, "api_token_workspace_missing", "API token is not bound to a workspace"
                )
            if bound != workspace_id:
                raise _workspace_error(
                    403, "workspace_mismatch", "The workspace does not match the API token workspace"
                )
        return workspace_id

    @router.put("/workspaces/{workspace_id}/avatar", response_model=AvatarOut)
    @request_body_limit(AVATAR_MAX_UPLOAD_BYTES)
    async def set_workspace_avatar(
        workspace_id: str, request: Request, user: Any = current_user, db: AsyncSession = database
    ) -> dict[str, str]:
        # Read now: the permission check's transaction ends with a rollback,
        # which expires the user row.
        actor = user.id
        target = workspace_of(request, workspace_id, _workspace_not_found())
        limiter.check(request)
        await service(db).check_writer(target, actor)
        form = await read_multipart_form(
            request, malformed=_malformed, max_files=1, max_fields=8, max_part_size=64,
        )
        try:
            crop = Crop(*(_number(form, f"crop_{side}") for side in "xywh"))
            data = await _read_upload(form)
        finally:
            await form.close()
        image = await anyio.to_thread.run_sync(make_avatar, data, crop)
        digest = await service(db).set(target, actor, image)
        return {"avatar": workspace_avatar_url(target, digest, prefix=cfg.prefix)}

    @router.delete("/workspaces/{workspace_id}/avatar", status_code=204, response_class=Response)
    async def remove_workspace_avatar(
        workspace_id: str, request: Request, user: Any = current_user, db: AsyncSession = database
    ) -> Response:
        target = workspace_of(request, workspace_id, _workspace_not_found())
        await service(db).remove(target, user.id)
        return Response(status_code=204)

    @router.get(
        "/workspaces/{workspace_id}/avatar/{version}",
        response_class=Response,
        responses={
            200: {
                "description": "The picture, a square WebP",
                "content": {AVATAR_TYPE: {"schema": {"type": "string", "format": "binary"}}},
            }
        },
    )
    async def get_workspace_avatar(
        workspace_id: str,
        version: str,
        request: Request,
        user: Any = current_user,
        db: AsyncSession = database,
    ) -> Response:
        target = workspace_of(request, workspace_id, _not_found())
        stored = await service(db).served(target, user.id, version)
        if stored is None:
            raise _not_found()
        return Response(
            stored.image,
            media_type=AVATAR_TYPE,
            headers={**_SERVED_HEADERS, "ETag": f'"{avatar_version(stored.sha256)}"'},
        )

    declare_dependency_error_responses(
        set_workspace_avatar, _UPLOAD_REFUSED, RATE_LIMITED, *_CHANGE_REFUSALS
    )
    declare_dependency_error_responses(remove_workspace_avatar, *_CHANGE_REFUSALS)
    declare_dependency_error_responses(get_workspace_avatar, *_SERVED_REFUSALS)
    return router


__all__ = [
    "WorkspaceAvatarMixin",
    "WorkspaceAvatarRouterConfig",
    "WorkspaceAvatarService",
    "create_workspace_avatar_router",
    "workspace_avatar_url",
    "workspace_avatar_urls",
]
