"""Workspace management: make, rename and delete workspaces, their members'
roles, removing and leaving, and invite links that bring an existing account
in.

``inator_backend_kit.workspaces`` gives the workspace a request acts in and
the caller's list; this module gives the routes Settings → Workspace runs
(the ui-kit's ``SettingsGeneralPage``, ``SettingsMembersPage`` and
``JoinWorkspaceDialog``). The application owns the mapped classes and their
migration; the invite table only with invite links::

    class WorkspaceInvite(UUIDv7UserWorkspaceInviteMixin, Base):
        __tablename__ = "workspace_invites"

    app.include_router(
        create_workspace_management_router(WorkspaceManagementConfig(
            workspaces=jwt_workspace_config, user_model=User,
            invite_model=WorkspaceInvite, user_avatar_model=UserAvatar,
        )),
        prefix="/api",
    )

The routes (each for a signed-in browser; an API token is refused with ``403
workspace_management_browser_only``, as a token acts inside one workspace and
never manages it):

- ``POST /workspaces`` ``{name}``: a shared workspace with the caller its owner.
- ``GET /workspaces/{id}``: its name, members (each with ``can_remove``,
  ``can_change_role`` and the reasons they are off), an owner's pending invites,
  ``leave_blocked`` and ``delete_blocked``.
- ``PATCH /workspaces/{id}`` ``{name}``: rename (owners).
- ``DELETE /workspaces/{id}`` ``{confirm_name}``: delete with everything in it,
  for every member (owners; never a personal workspace; the name typed exactly).
- ``PATCH /workspaces/{id}/members/{user_id}`` ``{role}`` (owners).
- ``DELETE /workspaces/{id}/members/{user_id}``: an owner removes a member, a
  member removes themselves (leaves).
- ``POST /workspaces/{id}/invites`` ``{role, note, expires_in_days}``: a link's
  code, shown once (only its SHA-256 is kept); ``DELETE
  /workspaces/{id}/invites/{invite_id}`` revokes it (owners).
- ``GET /workspace-invites/{code}``: what the link offers; ``POST
  /workspace-invites/{code}/accept`` joins in its role and uses it up.

The rules every member route keeps: a personal workspace stays its owner's
(not deleted, not left, its owner not removed or demoted:
``409 workspace_personal``); a workspace keeps an owner (the only owner is not
demoted or removed and cannot leave: ``409 workspace_last_owner``); only an
owner changes the workspace, roles, members and invites
(``403 workspace_owner_required``); to a non-member the workspace does not
exist (``404 workspace_not_found``). A used, revoked, expired or unknown code
answers the same ``404 workspace_invite_not_found``, and so does a link whose
maker is no longer an enabled owner of the workspace: removing a member, a
member leaving and a change of role revoke the unused links that person made
there, and a disabled account's links wait until it is enabled again.

Hooks for what the application keeps beside the kit's tables: ``on_create``
seeds a new workspace; ``before_delete`` refuses a delete (raise) or returns
work to run after it committed (files on disk); ``before_member_removed``
hands on what references the membership or refuses; ``on_member_removed`` forgets
what a former member should not keep (their notifications about it) or
returns work to run after it committed (closing their live connections);
``detail_extra`` adds fields to ``GET /workspaces/{id}`` (with a
``detail_response_model`` subclassing :class:`WorkspaceDetailOut`).
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Literal

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .api_models import StrictResponseModel
from .dependency_error_responses import DependencyErrorResponse, declare_dependency_error_responses
from .ids import InvalidEntityId, entity_id_parser_for_model
from .request_auth import get_request_auth_context
from .uow import SQLAlchemyUnitOfWork
from .validation import StrictRequestModel, bounded_string
from .workspace_management_models import (
    INVITE_NOTE_MAX,
    IntegerUserWorkspaceInviteMixin,
    UUIDv7UserWorkspaceInviteMixin,
)
from .workspaces import WorkspaceConfig, WorkspaceRole, _workspace_error

OWNER = WorkspaceRole.OWNER.value
INVITE_CODE_BYTES = 24
INVITE_DAYS_MAX = 30
WORKSPACE_NAME_MAX = 128

WORKSPACE_NOT_FOUND = "workspace_not_found"
WORKSPACE_OWNER_REQUIRED = "workspace_owner_required"
WORKSPACE_PERSONAL = "workspace_personal"
WORKSPACE_LAST_OWNER = "workspace_last_owner"
WORKSPACE_CONFIRM_MISMATCH = "workspace_confirm_mismatch"
WORKSPACE_MEMBER_NOT_FOUND = "workspace_member_not_found"
WORKSPACE_INVITE_NOT_FOUND = "workspace_invite_not_found"
WORKSPACE_ALREADY_MEMBER = "workspace_already_member"
BROWSER_ONLY = "workspace_management_browser_only"

# Why a member's action is off, as the Members page shows it.
YOURSELF = "That’s you: leave from General"
REMOVE_OWNER_ONLY = "Only an owner removes members"
ROLE_OWNER_ONLY = "Only an owner changes roles"
THEIR_PERSONAL = "It’s their personal workspace: it stays theirs"
YOUR_PERSONAL = "Your personal workspace stays yours"
LAST_OWNER = "The only owner stays an owner: make another member an owner first"


def _not_found() -> HTTPException:
    return _workspace_error(404, WORKSPACE_NOT_FOUND, "Workspace not found")


def _owner_required() -> HTTPException:
    return _workspace_error(403, WORKSPACE_OWNER_REQUIRED, "Only an owner of the workspace can do this")


def _personal() -> HTTPException:
    return _workspace_error(
        409, WORKSPACE_PERSONAL, "A personal workspace stays with its owner: it cannot be deleted or left"
    )


def _last_owner() -> HTTPException:
    return _workspace_error(
        409, WORKSPACE_LAST_OWNER, "The workspace needs an owner: make someone else an owner first"
    )


def _member_not_found() -> HTTPException:
    return _workspace_error(404, WORKSPACE_MEMBER_NOT_FOUND, "Member not found")


def _invite_not_found() -> HTTPException:
    # Used, revoked, expired or never made: the same answer, so a code tells nothing.
    return _workspace_error(404, WORKSPACE_INVITE_NOT_FOUND, "Invite not found or no longer valid")


# ── Models ──────────────────────────────────────────────────────────────


# The invite mixins live in ``workspace_management_models``, which loads no
# transport; imported above.


# ── Contracts ───────────────────────────────────────────────────────────

# Text a database can store (``bounded_string``): NUL is a 422 naming the
# field, not a failed insert; a name is also one line.
WorkspaceName = Annotated[
    str, bounded_string(strip_whitespace=True, min_length=1, max_length=WORKSPACE_NAME_MAX, single_line=True)
]


class WorkspaceInviteRole(StrEnum):
    """An invite makes an editor or a viewer; an owner promotes them after."""

    EDITOR = "editor"
    VIEWER = "viewer"


class WorkspaceCreateIn(StrictRequestModel):
    name: WorkspaceName


class WorkspaceRenameIn(StrictRequestModel):
    name: WorkspaceName


class WorkspaceDeleteIn(StrictRequestModel):
    confirm_name: Annotated[str, bounded_string(max_length=200)]


class WorkspaceMemberRoleIn(StrictRequestModel):
    role: WorkspaceRole


class WorkspaceInviteCreateIn(StrictRequestModel):
    role: WorkspaceInviteRole = WorkspaceInviteRole.EDITOR
    note: Annotated[str, bounded_string(strip_whitespace=True, max_length=INVITE_NOTE_MAX, single_line=True)] | None = None
    expires_in_days: int = Field(default=7, ge=1, le=INVITE_DAYS_MAX)


class WorkspaceSummaryOut(StrictResponseModel):
    id: str
    name: str
    kind: Literal["personal", "shared"]
    role: WorkspaceRole


class WorkspaceMemberReasonsOut(StrictResponseModel):
    """Why an action is off for the member, by action; null where it is on."""

    remove: str | None = None
    change_role: str | None = None


class WorkspaceMemberOut(StrictResponseModel):
    user_id: str
    username: str
    role: WorkspaceRole
    joined_at: datetime | None
    last_seen: datetime | None
    avatar: str | None
    you: bool
    personal_owner: bool
    can_remove: bool
    can_change_role: bool
    reasons: WorkspaceMemberReasonsOut


class WorkspaceInviteOut(StrictResponseModel):
    id: str
    role: WorkspaceInviteRole
    note: str | None
    created_at: datetime | None
    expires_at: datetime
    created_by: str | None


class WorkspaceInviteCreatedOut(WorkspaceInviteOut):
    code: str


class WorkspaceDetailOut(StrictResponseModel):
    id: str
    name: str
    kind: Literal["personal", "shared"]
    role: WorkspaceRole
    avatar: str | None
    created_at: datetime | None
    members: list[WorkspaceMemberOut]
    invites: list[WorkspaceInviteOut]
    leave_blocked: Literal["personal", "last_owner"] | None
    delete_blocked: Literal["personal", "not_owner"] | None


class WorkspaceInvitePreviewOut(StrictResponseModel):
    workspace_name: str
    role: WorkspaceInviteRole
    invited_by: str | None
    expires_at: datetime
    already_member: bool


class WorkspaceOkOut(StrictResponseModel):
    ok: bool


# ── Config ──────────────────────────────────────────────────────────────

AfterDelete = Callable[[], Awaitable[None]]
# Work a hook hands back to run once its change committed (files on disk, a
# live connection to close), shielded from the request's cancellation.
AfterCommit = AfterDelete


@dataclass(frozen=True)
class WorkspaceManagementConfig:
    """Glue between the management routes and one application.

    ``workspaces`` is the application's ``WorkspaceConfig`` for a browser
    session (the bundle's ``jwt_config``); ``user_model`` its accounts
    (``username``). ``invite_model`` turns the invite routes on.
    ``user_avatar_model`` gives each member their picture,
    ``browser_session_model`` and ``api_token_model`` their last activity.
    ``prefix`` is where the application mounts the router (picture URLs).
    """

    workspaces: WorkspaceConfig
    user_model: type
    invite_model: type | None = None
    user_avatar_model: type | None = None
    browser_session_model: type | None = None
    api_token_model: type | None = None
    prefix: str = "/api"
    # (db, workspace, owner) after a new workspace and its owner are flushed.
    on_create: Callable[[AsyncSession, Any, Any], Awaitable[None]] | None = None
    # (db, workspace) before the delete, in its transaction: raise to refuse;
    # return a coroutine function to run once the delete committed.
    before_delete: Callable[[AsyncSession, Any], Awaitable[AfterDelete | None]] | None = None
    # (db, workspace_id, user_id) in the removal's transaction; return a
    # coroutine function to run once the removal committed (close what the
    # former member still has open, which must not reopen before the commit).
    on_member_removed: Callable[[AsyncSession, Any, Any], Awaitable[AfterCommit | None]] | None = None
    # (db, workspace_id, user_id, actor_id) in the removal's transaction, after
    # the kit's own checks and before the membership row goes, under the
    # workspace's lock (database work only): hand on rows that reference the
    # membership (a RESTRICT foreign key would refuse the delete), or refuse
    # the removal (raise a semantic error from ``inator_backend_kit.errors``,
    # e.g. ``ConflictError``, in the app's catalog). ``actor_id`` is who
    # asked: an owner removing the member, or the member leaving.
    before_member_removed: Callable[[AsyncSession, Any, Any, Any], Awaitable[None]] | None = None
    # (db, workspace, membership) → more fields for GET /workspaces/{id}.
    detail_extra: Callable[[AsyncSession, Any, Any], Awaitable[dict[str, Any]]] | None = None
    detail_response_model: type[BaseModel] = WorkspaceDetailOut


async def _run_after_commit(after: AfterCommit) -> None:
    """Run the work a hook handed back to its end once its change committed.

    The change is in the database whatever happens to the request now, so the
    work outside it (files on disk, a former member's live connections) must
    not stop half way: a cancellation (a disconnect, a shutdown) waits for it
    and is raised after. Both ways a request is cancelled are held back: the
    shielded scope keeps an anyio cancel scope (a task group, Starlette's
    middleware) from re-delivering, and the loop absorbs the task's own
    ``cancel()``, which the scope does not hold back. The work's own error
    wins over a pending cancellation: it is what the caller must hear.
    """
    work = asyncio.ensure_future(after())
    cancelled: asyncio.CancelledError | None = None
    with anyio.CancelScope(shield=True):
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError as exc:
                cancelled = exc
    work.result()
    if cancelled is not None:
        raise cancelled


# ── Rules ───────────────────────────────────────────────────────────────


def member_permissions(
    *, caller_is_owner: bool, you: bool, personal_owner: bool, owner: bool, owners: int
) -> tuple[bool, bool, WorkspaceMemberReasonsOut]:
    """What the caller may do to a member: remove them, change their role,
    and why not (the refusals the routes answer)."""

    last_owner = owner and owners <= 1
    if you:
        remove = YOURSELF
    elif not caller_is_owner:
        remove = REMOVE_OWNER_ONLY
    elif personal_owner:
        remove = THEIR_PERSONAL
    elif last_owner:
        remove = LAST_OWNER
    else:
        remove = None
    if not caller_is_owner:
        change_role = ROLE_OWNER_ONLY
    elif personal_owner:
        change_role = YOUR_PERSONAL if you else THEIR_PERSONAL
    elif last_owner:
        change_role = LAST_OWNER
    else:
        change_role = None
    reasons = WorkspaceMemberReasonsOut(remove=remove, change_role=change_role)
    return remove is None, change_role is None, reasons


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def hash_invite_code(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


class WorkspaceManagement:
    """The commands and queries, each in one unit of work on the request's
    session. A change locks the workspace row first (PostgreSQL), so two
    owners demoting each other cannot leave it without one."""

    def __init__(self, db: AsyncSession, cfg: WorkspaceManagementConfig) -> None:
        self.db = db
        self.cfg = cfg
        self.W = cfg.workspaces.workspace_model
        self.M = cfg.workspaces.membership_model
        self.U = cfg.user_model
        self.Invite = cfg.invite_model

    # ── reads ──

    async def _membership(self, user_id: Any, workspace_id: Any, *, lock: bool) -> tuple[Any, Any]:
        W, M = self.W, self.M
        if lock:
            # The workspace row first: every change to its members queues on it.
            locked = (
                await self.db.execute(select(W.id).where(W.id == workspace_id).with_for_update())
            ).scalar_one_or_none()
            if locked is None:
                raise _not_found()
        row = (
            await self.db.execute(
                select(W, M)
                .join(M, M.workspace_id == W.id)
                .where(W.id == workspace_id, M.user_id == user_id)
            )
        ).first()
        if row is None:
            raise _not_found()
        return row[0], row[1]

    async def _owners(self, workspace_id: Any) -> int:
        M = self.M
        return (
            await self.db.execute(
                select(func.count()).select_from(M).where(M.workspace_id == workspace_id, M.role == OWNER)
            )
        ).scalar_one()

    async def _usernames(self, user_ids: list[Any]) -> dict[Any, str]:
        if not user_ids:
            return {}
        U = self.U
        rows = await self.db.execute(select(U.id, U.username).where(U.id.in_(user_ids)))
        return {user_id: name for user_id, name in rows}

    async def _last_seen(self, user_ids: list[Any]) -> dict[Any, datetime]:
        seen: dict[Any, datetime] = {}
        pairs = []
        if self.cfg.browser_session_model is not None:
            S = self.cfg.browser_session_model
            pairs.append((S.user_id, S.updated_at))
        if self.cfg.api_token_model is not None:
            T = self.cfg.api_token_model
            pairs.append((T.user_id, T.last_used_at))
        for owner, column in pairs:
            rows = await self.db.execute(
                select(owner, func.max(column)).where(owner.in_(user_ids)).group_by(owner)
            )
            for user_id, when in rows:
                when = _aware(when)
                if when is not None and (user_id not in seen or when > seen[user_id]):
                    seen[user_id] = when
        return seen

    async def _avatars(self, user_ids: list[Any]) -> dict[Any, str]:
        if self.cfg.user_avatar_model is None or not user_ids:
            return {}
        from .avatars import avatar_urls  # the photos extra

        return await avatar_urls(self.db, self.cfg.user_avatar_model, user_ids, prefix=self.cfg.prefix)

    async def _workspace_avatar(self, workspace_id: Any) -> str | None:
        model = self.cfg.workspaces.avatar_model
        if model is None:
            return None
        from .workspace_avatars import workspace_avatar_urls  # the photos extra

        urls = await workspace_avatar_urls(self.db, model, [workspace_id], prefix=self.cfg.prefix)
        return urls.get(workspace_id)

    def _member_out(
        self,
        membership: Any,
        username: str,
        *,
        workspace: Any,
        caller: Any,
        owners: int,
        seen: dict[Any, datetime],
        avatars: dict[Any, str],
    ) -> WorkspaceMemberOut:
        you = membership.user_id == caller.user_id
        personal_owner = membership.user_id == workspace.personal_owner_user_id
        can_remove, can_change_role, reasons = member_permissions(
            caller_is_owner=caller.role == OWNER,
            you=you,
            personal_owner=personal_owner,
            owner=membership.role == OWNER,
            owners=owners,
        )
        return WorkspaceMemberOut(
            user_id=str(membership.user_id),
            username=username,
            role=membership.role,
            joined_at=_aware(membership.created_at),
            last_seen=seen.get(membership.user_id),
            avatar=avatars.get(membership.user_id),
            you=you,
            personal_owner=personal_owner,
            can_remove=can_remove,
            can_change_role=can_change_role,
            reasons=reasons,
        )

    @staticmethod
    def _invite_out(invite: Any, creator: str | None) -> WorkspaceInviteOut:
        return WorkspaceInviteOut(
            id=str(invite.id),
            role=invite.role,
            note=invite.note,
            created_at=_aware(invite.created_at),
            expires_at=_aware(invite.expires_at),
            created_by=creator,
        )

    @staticmethod
    def summary(workspace: Any, membership: Any) -> WorkspaceSummaryOut:
        return WorkspaceSummaryOut(
            id=str(workspace.id), name=workspace.name, kind=workspace.kind, role=membership.role
        )

    async def detail(self, user_id: Any, workspace_id: Any) -> dict[str, Any]:
        async with SQLAlchemyUnitOfWork(self.db):
            workspace, caller = await self._membership(user_id, workspace_id, lock=False)
            M, U = self.M, self.U
            rows = (
                await self.db.execute(
                    select(M, U.username)
                    .join(U, U.id == M.user_id)
                    .where(M.workspace_id == workspace_id)
                    .order_by(M.created_at.asc(), U.username.asc())
                )
            ).all()
            owners = sum(1 for membership, _name in rows if membership.role == OWNER)
            ids = [membership.user_id for membership, _name in rows]
            seen = await self._last_seen(ids)
            avatars = await self._avatars(ids)
            members = [
                self._member_out(
                    membership, name, workspace=workspace, caller=caller,
                    owners=owners, seen=seen, avatars=avatars,
                )
                for membership, name in rows
            ]
            is_owner = caller.role == OWNER
            invites: list[WorkspaceInviteOut] = []
            if is_owner and self.Invite is not None:
                invites = await self._pending_invites(workspace_id)
            if workspace.personal_owner_user_id == user_id:
                leave_blocked = "personal"
            elif is_owner and owners <= 1:
                leave_blocked = "last_owner"
            else:
                leave_blocked = None
            if workspace.kind == "personal":
                delete_blocked = "personal"
            elif not is_owner:
                delete_blocked = "not_owner"
            else:
                delete_blocked = None
            out: dict[str, Any] = WorkspaceDetailOut(
                id=str(workspace.id),
                name=workspace.name,
                kind=workspace.kind,
                role=caller.role,
                avatar=await self._workspace_avatar(workspace.id),
                created_at=_aware(workspace.created_at),
                members=members,
                invites=invites,
                leave_blocked=leave_blocked,
                delete_blocked=delete_blocked,
            ).model_dump()
            if self.cfg.detail_extra is not None:
                out.update(await self.cfg.detail_extra(self.db, workspace, caller))
            return out

    async def _pending_invites(self, workspace_id: Any) -> list[WorkspaceInviteOut]:
        # Only links that work: a former or disabled owner's lets nobody in.
        N, U = self.Invite, self.U
        rows = (
            await self.db.execute(
                select(N, U.username)
                .outerjoin(U, U.id == N.created_by_user_id)
                .where(
                    N.workspace_id == workspace_id,
                    N.used_at.is_(None),
                    N.revoked_at.is_(None),
                    self._maker_may_invite(),
                )
                .order_by(N.created_at.asc())
            )
        ).all()
        now = _now()
        return [self._invite_out(invite, creator) for invite, creator in rows if _aware(invite.expires_at) > now]

    def _maker_may_invite(self) -> Any:
        """The invite's maker is an owner of its workspace now, and enabled."""

        N, M, U = self.Invite, self.M, self.U
        maker = (
            select(M.user_id)
            .join(U, U.id == M.user_id)
            .where(M.workspace_id == N.workspace_id, M.user_id == N.created_by_user_id, M.role == OWNER)
            .correlate(N)
        )
        if hasattr(U, "disabled_at"):
            maker = maker.where(U.disabled_at.is_(None))
        return maker.exists()

    # ── commands ──

    async def _revoke_invites_of(self, workspace_id: Any, member_id: Any) -> None:
        """End the unused links this person made here, for good: being an owner
        again later brings none of them back."""

        N = self.Invite
        if N is None:
            return
        await self.db.execute(
            update(N)
            .where(
                N.workspace_id == workspace_id,
                N.created_by_user_id == member_id,
                N.used_at.is_(None),
                N.revoked_at.is_(None),
            )
            .values(revoked_at=_now())
        )

    async def create(self, user_id: Any, name: str) -> WorkspaceSummaryOut:
        async with SQLAlchemyUnitOfWork(self.db) as uow:
            workspace = self.W(name=name, kind="shared", personal_owner_user_id=None)
            self.db.add(workspace)
            await self.db.flush()
            membership = self.M(workspace_id=workspace.id, user_id=user_id, role=OWNER)
            self.db.add(membership)
            await self.db.flush()
            if self.cfg.on_create is not None:
                await self.cfg.on_create(self.db, workspace, membership)
            result = self.summary(workspace, membership)
            await uow.commit()
            return result

    async def rename(self, user_id: Any, workspace_id: Any, name: str) -> WorkspaceSummaryOut:
        async with SQLAlchemyUnitOfWork(self.db) as uow:
            workspace, caller = await self._membership(user_id, workspace_id, lock=True)
            if caller.role != OWNER:
                raise _owner_required()
            workspace.name = name
            await self.db.flush()
            result = self.summary(workspace, caller)
            await uow.commit()
            return result

    async def delete(self, user_id: Any, workspace_id: Any, confirm_name: str) -> None:
        after: AfterDelete | None = None
        async with SQLAlchemyUnitOfWork(self.db) as uow:
            workspace, caller = await self._membership(user_id, workspace_id, lock=True)
            if caller.role != OWNER:
                raise _owner_required()
            if workspace.kind == "personal":
                raise _personal()
            if confirm_name != workspace.name:
                raise _workspace_error(
                    400, WORKSPACE_CONFIRM_MISMATCH, "Type the workspace's name exactly to delete it"
                )
            if self.cfg.before_delete is not None:
                after = await self.cfg.before_delete(self.db, workspace)
            # The database takes the rest with it (every workspace-owned row
            # cascades); an account whose default it was gets none (SET NULL).
            await self.db.execute(delete(self.W).where(self.W.id == workspace_id))
            await uow.commit()
        if after is not None:
            await _run_after_commit(after)

    async def _member(self, workspace_id: Any, member_id: Any) -> Any:
        M = self.M
        target = (
            await self.db.execute(
                select(M).where(M.workspace_id == workspace_id, M.user_id == member_id).with_for_update()
            )
        ).scalar_one_or_none()
        if target is None:
            raise _member_not_found()
        return target

    async def set_role(self, user_id: Any, workspace_id: Any, member_id: Any, role: str) -> WorkspaceMemberOut:
        async with SQLAlchemyUnitOfWork(self.db) as uow:
            workspace, caller = await self._membership(user_id, workspace_id, lock=True)
            if caller.role != OWNER:
                raise _owner_required()
            target = await self._member(workspace_id, member_id)
            if target.role != role:
                if member_id == workspace.personal_owner_user_id:
                    raise _personal()
                if target.role == OWNER and await self._owners(workspace_id) <= 1:
                    raise _last_owner()
                target.role = role
                await self.db.flush()
                await self._revoke_invites_of(workspace_id, member_id)
            names = await self._usernames([member_id])
            result = self._member_out(
                target,
                names.get(member_id, ""),
                workspace=workspace,
                caller=caller,
                owners=await self._owners(workspace_id),
                seen=await self._last_seen([member_id]),
                avatars=await self._avatars([member_id]),
            )
            await uow.commit()
            return result

    async def remove_member(self, user_id: Any, workspace_id: Any, member_id: Any) -> None:
        after: AfterCommit | None = None
        async with SQLAlchemyUnitOfWork(self.db) as uow:
            workspace, caller = await self._membership(user_id, workspace_id, lock=True)
            if member_id != user_id and caller.role != OWNER:
                raise _owner_required()
            target = await self._member(workspace_id, member_id)
            if member_id == workspace.personal_owner_user_id:
                raise _personal()
            if target.role == OWNER and await self._owners(workspace_id) <= 1:
                raise _last_owner()
            if self.cfg.before_member_removed is not None:
                await self.cfg.before_member_removed(self.db, workspace_id, member_id, user_id)
            M = self.M
            await self.db.execute(delete(M).where(M.workspace_id == workspace_id, M.user_id == member_id))
            await self._revoke_invites_of(workspace_id, member_id)
            # The workspace was their default: they get their own back.
            if hasattr(self.U, "default_workspace_id"):
                await self.db.execute(
                    update(self.U)
                    .where(self.U.id == member_id, self.U.default_workspace_id == workspace_id)
                    .values(default_workspace_id=None)
                )
            if self.cfg.on_member_removed is not None:
                after = await self.cfg.on_member_removed(self.db, workspace_id, member_id)
            await uow.commit()
        if after is not None:
            await _run_after_commit(after)

    async def create_invite(
        self, user_id: Any, username: str, workspace_id: Any, payload: WorkspaceInviteCreateIn
    ) -> WorkspaceInviteCreatedOut:
        async with SQLAlchemyUnitOfWork(self.db) as uow:
            _workspace, caller = await self._membership(user_id, workspace_id, lock=True)
            if caller.role != OWNER:
                raise _owner_required()
            code = secrets.token_urlsafe(INVITE_CODE_BYTES)
            now = _now()
            invite = self.Invite(
                workspace_id=workspace_id,
                code_hash=hash_invite_code(code),
                role=payload.role.value,
                note=payload.note or None,
                created_by_user_id=user_id,
                created_at=now,
                expires_at=now + timedelta(days=payload.expires_in_days),
            )
            self.db.add(invite)
            await self.db.flush()
            result = WorkspaceInviteCreatedOut(**self._invite_out(invite, username).model_dump(), code=code)
            await uow.commit()
            return result

    async def revoke_invite(self, user_id: Any, workspace_id: Any, invite_id: Any) -> None:
        N = self.Invite
        async with SQLAlchemyUnitOfWork(self.db) as uow:
            _workspace, caller = await self._membership(user_id, workspace_id, lock=True)
            if caller.role != OWNER:
                raise _owner_required()
            invite = (
                await self.db.execute(
                    select(N)
                    .where(
                        N.id == invite_id,
                        N.workspace_id == workspace_id,
                        N.used_at.is_(None),
                        N.revoked_at.is_(None),
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if invite is None:
                raise _invite_not_found()
            invite.revoked_at = _now()
            await self.db.flush()
            await uow.commit()

    async def _pending_invite(self, code: str, *, lock: bool) -> Any:
        N = self.Invite
        statement = select(N).where(
            N.code_hash == hash_invite_code(code),
            N.used_at.is_(None),
            N.revoked_at.is_(None),
            self._maker_may_invite(),
        )
        if lock:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        invite = (await self.db.execute(statement)).scalar_one_or_none()
        if invite is None or _aware(invite.expires_at) <= _now():
            raise _invite_not_found()
        return invite

    async def _is_member(self, workspace_id: Any, user_id: Any) -> bool:
        M = self.M
        return (
            await self.db.execute(
                select(M.user_id).where(M.workspace_id == workspace_id, M.user_id == user_id)
            )
        ).scalar_one_or_none() is not None

    async def preview_invite(self, user_id: Any, code: str) -> WorkspaceInvitePreviewOut:
        async with SQLAlchemyUnitOfWork(self.db):
            invite = await self._pending_invite(code, lock=False)
            name = (
                await self.db.execute(select(self.W.name).where(self.W.id == invite.workspace_id))
            ).scalar_one()
            inviter = None
            if invite.created_by_user_id is not None:
                inviter = (await self._usernames([invite.created_by_user_id])).get(invite.created_by_user_id)
            return WorkspaceInvitePreviewOut(
                workspace_name=name,
                role=invite.role,
                invited_by=inviter,
                expires_at=_aware(invite.expires_at),
                already_member=await self._is_member(invite.workspace_id, user_id),
            )

    async def accept_invite(self, user_id: Any, code: str) -> WorkspaceSummaryOut:
        """Joins the invite's workspace in its role; the invite is used up. A
        member already in it keeps the invite unused."""

        async with SQLAlchemyUnitOfWork(self.db) as uow:
            # The workspace row first, as every change takes it: the
            # membership's foreign key reaches it, and a delete holding it
            # cascades into this invite. Then the invite, read again under
            # its lock (a delete that committed meanwhile took both).
            found = await self._pending_invite(code, lock=False)
            locked = (
                await self.db.execute(
                    select(self.W.id).where(self.W.id == found.workspace_id).with_for_update()
                )
            ).scalar_one_or_none()
            if locked is None:
                raise _invite_not_found()
            invite = await self._pending_invite(code, lock=True)
            if await self._is_member(invite.workspace_id, user_id):
                raise _workspace_error(
                    409, WORKSPACE_ALREADY_MEMBER, "You are already a member of this workspace"
                )
            membership = self.M(workspace_id=invite.workspace_id, user_id=user_id, role=invite.role)
            self.db.add(membership)
            invite.used_at = _now()
            invite.used_by_user_id = user_id
            await self.db.flush()
            workspace = (
                await self.db.execute(select(self.W).where(self.W.id == invite.workspace_id))
            ).scalar_one()
            result = self.summary(workspace, membership)
            await uow.commit()
            return result


# ── Routes ──────────────────────────────────────────────────────────────

_NOT_FOUND = DependencyErrorResponse(
    404, "The workspace does not exist or the caller is not a member of it", codes=(WORKSPACE_NOT_FOUND,)
)
_BROWSER_ONLY = DependencyErrorResponse(
    403, "An API token does not manage workspaces", codes=(BROWSER_ONLY,)
)
_OWNER = DependencyErrorResponse(
    403, "Only an owner of the workspace can do this", codes=(WORKSPACE_OWNER_REQUIRED,)
)
_PERSONAL_OR_LAST = DependencyErrorResponse(
    409,
    "A personal workspace stays its owner's; a workspace keeps an owner",
    codes=(WORKSPACE_PERSONAL, WORKSPACE_LAST_OWNER),
)


def create_workspace_management_router(cfg: WorkspaceManagementConfig) -> APIRouter:
    router = APIRouter(tags=["workspaces"])
    workspaces = cfg.workspaces
    current_user = Depends(workspaces.get_current_user)
    database = Depends(workspaces.get_db)
    parse_workspace = entity_id_parser_for_model(workspaces.workspace_model, workspaces.workspace_id_parser)
    parse_user = entity_id_parser_for_model(cfg.user_model)

    def browser_only(request: Request) -> None:
        auth = get_request_auth_context(request)
        if auth is not None and auth.kind == "api_token":
            raise _workspace_error(403, BROWSER_ONLY, "An API token does not manage workspaces")

    def workspace_id_of(raw: str) -> Any:
        try:
            return parse_workspace(raw)
        except (InvalidEntityId, TypeError, ValueError) as error:
            raise _not_found() from error

    def member_id_of(raw: str) -> Any:
        try:
            return parse_user(raw)
        except (InvalidEntityId, TypeError, ValueError) as error:
            raise _member_not_found() from error

    def service(db: AsyncSession) -> WorkspaceManagement:
        return WorkspaceManagement(db, cfg)

    @router.post("/workspaces", response_model=WorkspaceSummaryOut, status_code=201)
    async def create_workspace(
        payload: WorkspaceCreateIn, request: Request, user: Any = current_user, db: AsyncSession = database
    ) -> WorkspaceSummaryOut:
        """A new shared workspace with the caller as its owner."""
        browser_only(request)
        return await service(db).create(user.id, payload.name)

    @router.get("/workspaces/{workspace_id}", response_model=cfg.detail_response_model)
    async def get_workspace(
        workspace_id: str, request: Request, user: Any = current_user, db: AsyncSession = database
    ) -> dict[str, Any]:
        """Its name, members (and an owner's pending invites)."""
        browser_only(request)
        actor = user.id
        return await service(db).detail(actor, workspace_id_of(workspace_id))

    @router.patch("/workspaces/{workspace_id}", response_model=WorkspaceSummaryOut)
    async def rename_workspace(
        workspace_id: str,
        payload: WorkspaceRenameIn,
        request: Request,
        user: Any = current_user,
        db: AsyncSession = database,
    ) -> WorkspaceSummaryOut:
        browser_only(request)
        actor = user.id
        return await service(db).rename(actor, workspace_id_of(workspace_id), payload.name)

    @router.delete("/workspaces/{workspace_id}", response_model=WorkspaceOkOut)
    async def delete_workspace(
        workspace_id: str,
        payload: WorkspaceDeleteIn,
        request: Request,
        user: Any = current_user,
        db: AsyncSession = database,
    ) -> WorkspaceOkOut:
        """Delete it with everything in it, for every member (owners; not a
        personal workspace; ``confirm_name`` its name typed by hand)."""
        browser_only(request)
        actor = user.id
        await service(db).delete(actor, workspace_id_of(workspace_id), payload.confirm_name)
        return WorkspaceOkOut(ok=True)

    @router.patch("/workspaces/{workspace_id}/members/{member_id}", response_model=WorkspaceMemberOut)
    async def set_member_role(
        workspace_id: str,
        member_id: str,
        payload: WorkspaceMemberRoleIn,
        request: Request,
        user: Any = current_user,
        db: AsyncSession = database,
    ) -> WorkspaceMemberOut:
        browser_only(request)
        actor = user.id
        return await service(db).set_role(
            actor, workspace_id_of(workspace_id), member_id_of(member_id), payload.role.value
        )

    @router.delete("/workspaces/{workspace_id}/members/{member_id}", response_model=WorkspaceOkOut)
    async def remove_member(
        workspace_id: str, member_id: str, request: Request, user: Any = current_user, db: AsyncSession = database
    ) -> WorkspaceOkOut:
        """An owner removes a member; a member removes themselves (leaves)."""
        browser_only(request)
        actor = user.id
        await service(db).remove_member(actor, workspace_id_of(workspace_id), member_id_of(member_id))
        return WorkspaceOkOut(ok=True)

    member_refusals = (_BROWSER_ONLY, _NOT_FOUND)
    declare_dependency_error_responses(create_workspace, _BROWSER_ONLY)
    declare_dependency_error_responses(get_workspace, *member_refusals)
    declare_dependency_error_responses(rename_workspace, *member_refusals, _OWNER)
    declare_dependency_error_responses(
        delete_workspace,
        *member_refusals,
        _OWNER,
        DependencyErrorResponse(409, "A personal workspace is not deleted", codes=(WORKSPACE_PERSONAL,)),
        DependencyErrorResponse(400, "The typed name is not the workspace's", codes=(WORKSPACE_CONFIRM_MISMATCH,)),
    )
    member_not_found = DependencyErrorResponse(
        404, "The workspace or the member does not exist", codes=(WORKSPACE_NOT_FOUND, WORKSPACE_MEMBER_NOT_FOUND)
    )
    declare_dependency_error_responses(set_member_role, _BROWSER_ONLY, member_not_found, _OWNER, _PERSONAL_OR_LAST)
    declare_dependency_error_responses(remove_member, _BROWSER_ONLY, member_not_found, _OWNER, _PERSONAL_OR_LAST)

    if cfg.invite_model is None:
        return router

    def invite_id_of(raw: str) -> Any:
        try:
            return entity_id_parser_for_model(cfg.invite_model)(raw)
        except (InvalidEntityId, TypeError, ValueError) as error:
            raise _invite_not_found() from error

    @router.post(
        "/workspaces/{workspace_id}/invites", response_model=WorkspaceInviteCreatedOut, status_code=201
    )
    async def create_invite(
        workspace_id: str,
        payload: WorkspaceInviteCreateIn,
        request: Request,
        user: Any = current_user,
        db: AsyncSession = database,
    ) -> WorkspaceInviteCreatedOut:
        """A link's code, shown this once (owners)."""
        browser_only(request)
        actor, name = user.id, user.username
        return await service(db).create_invite(actor, name, workspace_id_of(workspace_id), payload)

    @router.delete("/workspaces/{workspace_id}/invites/{invite_id}", response_model=WorkspaceOkOut)
    async def revoke_invite(
        workspace_id: str, invite_id: str, request: Request, user: Any = current_user, db: AsyncSession = database
    ) -> WorkspaceOkOut:
        browser_only(request)
        actor = user.id
        await service(db).revoke_invite(actor, workspace_id_of(workspace_id), invite_id_of(invite_id))
        return WorkspaceOkOut(ok=True)

    @router.get("/workspace-invites/{code}", response_model=WorkspaceInvitePreviewOut)
    async def preview_invite(
        code: str, request: Request, user: Any = current_user, db: AsyncSession = database
    ) -> WorkspaceInvitePreviewOut:
        """What the link offers, before it is accepted."""
        browser_only(request)
        actor = user.id
        return await service(db).preview_invite(actor, code)

    @router.post("/workspace-invites/{code}/accept", response_model=WorkspaceSummaryOut)
    async def accept_invite(
        code: str, request: Request, user: Any = current_user, db: AsyncSession = database
    ) -> WorkspaceSummaryOut:
        """Join the workspace in the invite's role; the link is used up."""
        browser_only(request)
        actor = user.id
        return await service(db).accept_invite(actor, code)

    invite_not_found = DependencyErrorResponse(
        404, "Used, revoked, expired or unknown", codes=(WORKSPACE_INVITE_NOT_FOUND,)
    )
    declare_dependency_error_responses(create_invite, *member_refusals, _OWNER)
    declare_dependency_error_responses(
        revoke_invite,
        _BROWSER_ONLY,
        DependencyErrorResponse(
            404, "The workspace or the invite does not exist",
            codes=(WORKSPACE_NOT_FOUND, WORKSPACE_INVITE_NOT_FOUND),
        ),
        _OWNER,
    )
    declare_dependency_error_responses(preview_invite, _BROWSER_ONLY, invite_not_found)
    declare_dependency_error_responses(
        accept_invite,
        _BROWSER_ONLY,
        invite_not_found,
        DependencyErrorResponse(409, "Already a member", codes=(WORKSPACE_ALREADY_MEMBER,)),
    )
    return router


__all__ = [
    "INVITE_DAYS_MAX",
    "AfterCommit",
    "IntegerUserWorkspaceInviteMixin",
    "UUIDv7UserWorkspaceInviteMixin",
    "WorkspaceCreateIn",
    "WorkspaceDeleteIn",
    "WorkspaceDetailOut",
    "WorkspaceInviteCreateIn",
    "WorkspaceInviteCreatedOut",
    "WorkspaceInviteOut",
    "WorkspaceInvitePreviewOut",
    "WorkspaceInviteRole",
    "WorkspaceManagement",
    "WorkspaceManagementConfig",
    "WorkspaceMemberOut",
    "WorkspaceMemberReasonsOut",
    "WorkspaceMemberRoleIn",
    "WorkspaceOkOut",
    "WorkspaceRenameIn",
    "WorkspaceSummaryOut",
    "create_workspace_management_router",
    "hash_invite_code",
    "member_permissions",
]
