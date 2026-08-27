"""Workspace context, membership authorization, and personal provisioning."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .ids import EntityIdParser, InvalidEntityId, entity_id_parser_for_model
from .context import OperationAuthKind, OperationContext
from .request_auth import RequestAuthContext, get_request_auth_context
from .api_models import WorkspaceListOut


class WorkspaceRole(StrEnum):
    OWNER = "owner"
    EDITOR = "editor"
    VIEWER = "viewer"


WRITE_WORKSPACE_ROLES = frozenset({WorkspaceRole.OWNER, WorkspaceRole.EDITOR})


@dataclass(frozen=True)
class WorkspaceContext:
    workspace: Any
    membership: Any
    user: Any
    auth: RequestAuthContext | None = None

    @property
    def id(self) -> Any:
        return self.workspace.id

    @property
    def actor_id(self) -> Any:
        return self.user.id

    @property
    def role(self) -> WorkspaceRole:
        try:
            return WorkspaceRole(self.membership.role)
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "workspace_role_invalid",
                    "message": "Workspace membership role is invalid",
                },
            ) from exc

    @property
    def can_write(self) -> bool:
        return self.role in WRITE_WORKSPACE_ROLES


@dataclass(frozen=True)
class WorkspaceConfig:
    workspace_model: type
    membership_model: type
    get_db: Callable[..., Any]
    get_current_user: Callable[..., Any]
    header: str = "X-Workspace-ID"
    workspace_id_parser: EntityIdParser | None = None
    response_model: type[BaseModel] | None = None


def operation_context_from_workspace(
    context: WorkspaceContext,
    *,
    role: str | None = None,
    auth_kind: OperationAuthKind | None = None,
    request_id: str | None = None,
) -> OperationContext:
    """Snapshot verified ORM-backed workspace data into application scalars.

    The returned value is safe to keep after the authentication/read
    transaction is released.  Applications can override ``role`` for bounded
    derived roles such as ``admin`` and ``auth_kind`` for JWT-only adapters.
    """

    if not isinstance(context, WorkspaceContext):
        raise TypeError("context must be a WorkspaceContext")
    resolved_auth_kind = (
        auth_kind
        if auth_kind is not None
        else context.auth.kind
        if context.auth is not None
        else None
    )
    return OperationContext(
        actor_id=context.actor_id,
        workspace_id=context.id,
        role=role if role is not None else context.role.value,
        auth_kind=resolved_auth_kind,
        request_id=request_id,
    )


def _workspace_error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message},
    )


def _parse_workspace_id(parser: EntityIdParser, value: Any) -> Any:
    try:
        return parser(value)
    except (InvalidEntityId, ValueError, TypeError) as exc:
        raise _workspace_error(
            400,
            "workspace_id_invalid",
            "X-Workspace-ID must be a valid workspace ID",
        ) from exc


def make_get_current_workspace(cfg: WorkspaceConfig):
    """Build a dependency that resolves request workspace membership.

    Resolution order is explicit ``X-Workspace-ID``, an API token's immutable
    workspace scope, then the only membership available to a user.  If a user
    belongs to multiple workspaces the header is required.  The dependency
    never reads a workspace ID from a request body.
    """

    W, M = cfg.workspace_model, cfg.membership_model
    parse_workspace_id = entity_id_parser_for_model(W, cfg.workspace_id_parser)

    async def get_current_workspace(
        request: Request,
        user: Any = Depends(cfg.get_current_user),
        db: AsyncSession = Depends(cfg.get_db),
        workspace_header: str | None = Header(default=None, alias=cfg.header),
    ) -> WorkspaceContext:
        auth = get_request_auth_context(request)
        token_workspace_id = None
        if auth is not None and auth.kind == "api_token":
            token_workspace_id = getattr(auth.api_token, "workspace_id", None)
            if token_workspace_id is None:
                raise _workspace_error(
                    401,
                    "api_token_workspace_missing",
                    "API token is not bound to a workspace",
                )

        # Reading the value through Header exposes the contract in OpenAPI.
        # The request fallback keeps direct dependency calls convenient in
        # unit tests and custom integrations.
        raw_header = (
            workspace_header
            if isinstance(workspace_header, str)
            else request.headers.get(cfg.header)
        )
        selected_workspace_id = None
        if raw_header:
            selected_workspace_id = _parse_workspace_id(parse_workspace_id, raw_header)
            if (
                token_workspace_id is not None
                and selected_workspace_id != token_workspace_id
            ):
                raise _workspace_error(
                    403,
                    "workspace_mismatch",
                    "X-Workspace-ID does not match the API token workspace",
                )
        elif token_workspace_id is not None:
            selected_workspace_id = token_workspace_id

        if selected_workspace_id is None:
            rows = (
                await db.execute(
                    select(W, M)
                    .join(M, M.workspace_id == W.id)
                    .where(M.user_id == user.id)
                    .order_by(W.created_at.asc(), W.id.asc())
                    .limit(2)
                )
            ).all()
            if not rows:
                raise _workspace_error(
                    403,
                    "workspace_unavailable",
                    "User does not have access to a workspace",
                )
            if len(rows) > 1:
                raise _workspace_error(
                    400,
                    "workspace_required",
                    "X-Workspace-ID is required when multiple workspaces are available",
                )
            workspace, membership = rows[0]
            return WorkspaceContext(
                workspace=workspace,
                membership=membership,
                user=user,
                auth=auth,
            )

        row = (
            await db.execute(
                select(W, M)
                .join(M, M.workspace_id == W.id)
                .where(W.id == selected_workspace_id, M.user_id == user.id)
            )
        ).one_or_none()
        if row is None:
            # The same response covers a missing workspace and a workspace
            # owned by somebody else, avoiding an existence oracle.
            raise _workspace_error(
                404,
                "workspace_not_found",
                "Workspace not found",
            )
        workspace, membership = row
        return WorkspaceContext(
            workspace=workspace,
            membership=membership,
            user=user,
            auth=auth,
        )

    return get_current_workspace


def make_require_workspace_roles(
    get_current_workspace: Callable[..., Any],
    *allowed_roles: WorkspaceRole | str,
):
    """Require one of ``allowed_roles`` and return the workspace context."""

    roles = frozenset(WorkspaceRole(role) for role in allowed_roles)
    if not roles:
        raise ValueError("At least one workspace role is required")

    async def require_workspace_role(
        context: WorkspaceContext = Depends(get_current_workspace),
    ) -> WorkspaceContext:
        if context.role not in roles:
            raise _workspace_error(
                403,
                "workspace_read_only",
                "Workspace role does not permit this operation",
            )
        return context

    return require_workspace_role


async def _workspace_rows(
    db: AsyncSession,
    workspace_model: type,
    membership_model: type,
    user: Any,
) -> list[tuple[Any, Any]]:
    W, M = workspace_model, membership_model
    return list(
        (
            await db.execute(
                select(W, M)
                .join(M, M.workspace_id == W.id)
                .where(M.user_id == user.id)
                .order_by(W.created_at.asc(), W.id.asc())
            )
        ).all()
    )


def workspace_out(workspace: Any, membership: Any) -> dict[str, Any]:
    return {
        "id": str(workspace.id),
        "name": workspace.name,
        "kind": workspace.kind,
        "role": WorkspaceRole(membership.role).value,
    }


async def workspace_me_payload(
    db: AsyncSession,
    workspace_model: type,
    membership_model: type,
    user: Any,
) -> dict[str, Any]:
    """Return the workspace projection merged into ``/auth/me``."""

    rows = await _workspace_rows(db, workspace_model, membership_model, user)
    explicit_default_id = getattr(user, "default_workspace_id", None)
    default = next(
        (
            workspace
            for workspace, _membership in rows
            if explicit_default_id is not None
            and workspace.id == explicit_default_id
        ),
        None,
    )
    if default is None:
        default = next(
            (
                workspace
                for workspace, _membership in rows
                if getattr(workspace, "personal_owner_user_id", None) == user.id
            ),
            rows[0][0] if rows else None,
        )
    return {
        "workspaces": [workspace_out(workspace, membership) for workspace, membership in rows],
        "default_workspace_id": str(default.id) if default is not None else None,
    }


def make_workspace_me_extra(workspace_model: type, membership_model: type):
    """Build the async ``AuthConfig.me_extra_fn`` workspace serializer."""

    async def me_extra(user: Any, db: AsyncSession) -> dict[str, Any]:
        return await workspace_me_payload(
            db,
            workspace_model,
            membership_model,
            user,
        )

    me_extra.__inator_response_model__ = WorkspaceListOut
    return me_extra


def make_personal_workspace_provisioner(
    workspace_model: type,
    membership_model: type,
    name_fn: Callable[[Any], str] | None = None,
):
    """Build an idempotent after-registration personal workspace hook."""

    W, M = workspace_model, membership_model
    resolve_name = name_fn or (lambda _user: "Personal")

    async def provision(user: Any, db: AsyncSession) -> Any:
        workspace = (
            await db.execute(
                select(W).where(W.personal_owner_user_id == user.id)
            )
        ).scalar_one_or_none()
        if workspace is None:
            workspace = W(
                name=resolve_name(user),
                kind="personal",
                personal_owner_user_id=user.id,
            )
            db.add(workspace)
            await db.flush()

        membership = (
            await db.execute(
                select(M).where(
                    M.workspace_id == workspace.id,
                    M.user_id == user.id,
                )
            )
        ).scalar_one_or_none()
        if membership is None:
            db.add(
                M(
                    workspace_id=workspace.id,
                    user_id=user.id,
                    role=WorkspaceRole.OWNER.value,
                )
            )
        elif membership.role != WorkspaceRole.OWNER.value:
            membership.role = WorkspaceRole.OWNER.value
        if (
            hasattr(user, "default_workspace_id")
            and user.default_workspace_id != workspace.id
        ):
            user.default_workspace_id = workspace.id
        return workspace

    return provision


def create_workspaces_router(
    cfg: WorkspaceConfig,
    *,
    prefix: str = "/workspaces",
) -> APIRouter:
    """Expose the caller's memberships without requiring workspace context."""

    router = APIRouter(prefix=prefix, tags=["workspaces"])

    @router.get("", response_model=cfg.response_model or WorkspaceListOut)
    async def list_workspaces(
        user: Any = Depends(cfg.get_current_user),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict[str, Any]:
        return await workspace_me_payload(
            db,
            cfg.workspace_model,
            cfg.membership_model,
            user,
        )

    return router
