"""Workspace context, membership authorization, and personal provisioning."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from enum import StrEnum
from inspect import isawaitable
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .audit import bind_audit_context
from .ids import EntityIdParser, InvalidEntityId, entity_id_parser_for_model
from .context import OperationAuthKind, OperationContext
from .request_auth import RequestAuthContext, get_request_auth_context
from .api_models import WorkspaceListOut
from .dependency_error_responses import (
    DependencyErrorResponse,
    declare_dependency_error_responses,
)
from .uow import close_clean_read_transaction


class WorkspaceRole(StrEnum):
    OWNER = "owner"
    EDITOR = "editor"
    VIEWER = "viewer"


WRITE_WORKSPACE_ROLES = frozenset({WorkspaceRole.OWNER, WorkspaceRole.EDITOR})
READ_ONLY_WORKSPACE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

WorkspaceOperationProjector = Callable[["WorkspaceContext"], OperationContext]
WorkspaceOperationAuditBinder = Callable[
    [AsyncSession, OperationContext],
    Awaitable[None] | None,
]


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
    # The application's workspace pictures table
    # (``inator_backend_kit.workspace_avatars``): each row of ``GET
    # /workspaces`` then carries its ``avatar`` URL, under ``avatar_prefix``
    # (the API prefix the picture routes are mounted under).
    avatar_model: type | None = None
    avatar_prefix: str = "/api"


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


def _bind_workspace_operation_audit(
    session: AsyncSession,
    context: OperationContext,
) -> None:
    bind_audit_context(
        session,
        actor_id=context.actor_id,
        workspace_id=context.workspace_id,
    )


def make_workspace_operation_dependency(
    get_current_workspace: Callable[..., Any],
    get_db: Callable[..., Any],
    *,
    read_methods: Collection[str] = READ_ONLY_WORKSPACE_METHODS,
    write_roles: Collection[WorkspaceRole | str] = WRITE_WORKSPACE_ROLES,
    project_operation: WorkspaceOperationProjector = operation_context_from_workspace,
    close_authorization_transaction: bool = False,
    audit_binder: WorkspaceOperationAuditBinder | None = _bind_workspace_operation_audit,
):
    """Build a request dependency that returns verified application scalars.

    Methods outside ``read_methods`` require one of ``write_roles``.  The
    verified ORM-backed workspace is projected before an optional clean-read
    transaction rollback, and only the scalar :class:`OperationContext` is
    returned to the handler.  Audit binding happens after that transaction
    boundary so the first domain statement starts a fresh transaction.

    ``project_operation`` receives only the verified workspace and must return
    an ``OperationContext`` synchronously while preserving its verified actor
    and workspace identifiers.  ``audit_binder`` receives only the request
    session and scalar operation context and may be synchronous or
    asynchronous.  Applications can therefore retain bounded role projection
    or audit policy without importing app code into this package.  Pass
    ``audit_binder=None`` only for dependencies that deliberately do not expose
    the request session to domain writes, such as a separately managed stream.
    """

    if isinstance(read_methods, str):
        raise TypeError("read_methods must be a collection of HTTP methods")
    normalized_read_methods: set[str] = set()
    for method in read_methods:
        if not isinstance(method, str) or not method.strip():
            raise ValueError("read_methods must contain non-empty HTTP method strings")
        normalized_read_methods.add(method.strip().upper())

    if isinstance(write_roles, str):
        raise TypeError("write_roles must be a collection of workspace roles")
    roles = frozenset(WorkspaceRole(role) for role in write_roles)
    if not roles:
        raise ValueError("At least one write workspace role is required")
    if not callable(project_operation):
        raise TypeError("project_operation must be callable")
    if audit_binder is not None and not callable(audit_binder):
        raise TypeError("audit_binder must be callable or None")

    async def get_workspace_operation(
        request: Request,
        workspace: WorkspaceContext = Depends(get_current_workspace),
        db: AsyncSession = Depends(get_db),
    ) -> OperationContext:
        if request.method.upper() not in normalized_read_methods and workspace.role not in roles:
            raise _workspace_error(
                403,
                "workspace_read_only",
                "Workspace role does not permit this operation",
            )

        operation = project_operation(workspace)
        if not isinstance(operation, OperationContext):
            raise TypeError("project_operation must return an OperationContext")
        if operation.actor_id != workspace.actor_id:
            raise ValueError("project_operation must preserve the verified actor_id")
        if operation.workspace_id != workspace.id:
            raise ValueError(
                "project_operation must preserve the verified workspace_id"
            )

        if close_authorization_transaction:
            await close_clean_read_transaction(db)

        if audit_binder is not None:
            result = audit_binder(db, operation)
            if isawaitable(result):
                await result
        return operation

    declare_dependency_error_responses(
        get_workspace_operation,
        # A read method is never refused for being read-only; a role the kit
        # does not know is refused on every method.
        DependencyErrorResponse(
            403,
            _ROLE_REFUSAL,
            codes=("workspace_read_only",),
            except_methods=frozenset(normalized_read_methods),
        ),
        DependencyErrorResponse(403, _ROLE_REFUSAL, codes=("workspace_role_invalid",)),
    )
    return get_workspace_operation


# What the two dependencies below raise, for the OpenAPI document.
WORKSPACE_REFUSALS = (
    DependencyErrorResponse(
        400,
        "The workspace header is not a workspace ID, or it is missing while the "
        "user belongs to several workspaces",
        codes=("workspace_id_invalid", "workspace_required"),
    ),
    DependencyErrorResponse(
        401,
        "The API token is not bound to a workspace",
        codes=("api_token_workspace_missing",),
    ),
    DependencyErrorResponse(
        403,
        "The user has no workspace, or the workspace header names another "
        "workspace than the API token's",
        codes=("workspace_mismatch", "workspace_unavailable"),
    ),
    DependencyErrorResponse(
        404,
        "The workspace does not exist or the user is not a member of it",
        codes=("workspace_not_found",),
    ),
)
_ROLE_REFUSAL = "The user's role in the workspace does not permit this operation"
_ROLE_REFUSAL_CODES = ("workspace_read_only", "workspace_role_invalid")
WORKSPACE_ROLE_REFUSED = DependencyErrorResponse(
    403, _ROLE_REFUSAL, codes=_ROLE_REFUSAL_CODES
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


WorkspaceResolver = Callable[
    [Request, Any, AsyncSession, str | None], Awaitable[WorkspaceContext]
]

_RESOLUTION_ATTRIBUTE = "__inator_workspace_resolution__"


@dataclass(frozen=True)
class WorkspaceResolution:
    """How a workspace dependency the kit built picks its workspace.

    ``resolve(request, user, db, workspace_id)`` gives the same verdict the
    dependency gives a request whose ``X-Workspace-ID`` is ``workspace_id``
    (``None``: no header): the same membership lookup, role rule and refusals.
    A route that takes the workspace from somewhere the dependency never
    reads, such as ``POST /tokens``'s body, uses it to apply the
    application's own rule rather than a copy of it. ``config`` names the
    workspace and membership models; ``refusals`` is what ``resolve`` may
    raise, for the OpenAPI document.
    """

    config: WorkspaceConfig
    resolve: WorkspaceResolver
    refusals: tuple[DependencyErrorResponse, ...]


def workspace_resolution(dependency: Any) -> WorkspaceResolution | None:
    """The :class:`WorkspaceResolution` of a dependency built by
    :func:`make_get_current_workspace` or :func:`make_require_workspace_roles`;
    ``None`` for any other callable."""

    resolution = getattr(dependency, _RESOLUTION_ATTRIBUTE, None)
    return resolution if isinstance(resolution, WorkspaceResolution) else None


def make_get_current_workspace(cfg: WorkspaceConfig):
    """Build a dependency that resolves request workspace membership.

    Resolution order is explicit ``X-Workspace-ID``, an API token's immutable
    workspace scope, then the only membership available to a user.  If a user
    belongs to multiple workspaces the header is required.  The dependency
    never reads a workspace ID from a request body; a route that does applies
    the same rule through :func:`workspace_resolution`.
    """

    W, M = cfg.workspace_model, cfg.membership_model
    parse_workspace_id = entity_id_parser_for_model(W, cfg.workspace_id_parser)

    async def get_current_workspace(
        request: Request,
        user: Any = Depends(cfg.get_current_user),
        db: AsyncSession = Depends(cfg.get_db),
        workspace_header: str | None = Header(default=None, alias=cfg.header),
    ) -> WorkspaceContext:
        # Reading the value through Header exposes the contract in OpenAPI.
        # The request fallback keeps direct dependency calls convenient in
        # unit tests and custom integrations.
        raw_header = (
            workspace_header
            if isinstance(workspace_header, str)
            else request.headers.get(cfg.header)
        )
        return await resolve(request, user, db, raw_header)

    async def resolve(
        request: Request,
        user: Any,
        db: AsyncSession,
        raw_header: str | None,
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

    declare_dependency_error_responses(get_current_workspace, *WORKSPACE_REFUSALS)
    setattr(
        get_current_workspace,
        _RESOLUTION_ATTRIBUTE,
        WorkspaceResolution(config=cfg, resolve=resolve, refusals=WORKSPACE_REFUSALS),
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

    def check(context: WorkspaceContext) -> WorkspaceContext:
        if context.role not in roles:
            raise _workspace_error(
                403,
                "workspace_read_only",
                "Workspace role does not permit this operation",
            )
        return context

    async def require_workspace_role(
        context: WorkspaceContext = Depends(get_current_workspace),
    ) -> WorkspaceContext:
        return check(context)

    declare_dependency_error_responses(require_workspace_role, WORKSPACE_ROLE_REFUSED)
    inner = workspace_resolution(get_current_workspace)
    if inner is not None:

        async def resolve(
            request: Request,
            user: Any,
            db: AsyncSession,
            raw_header: str | None,
        ) -> WorkspaceContext:
            return check(await inner.resolve(request, user, db, raw_header))

        setattr(
            require_workspace_role,
            _RESOLUTION_ATTRIBUTE,
            WorkspaceResolution(
                config=inner.config,
                resolve=resolve,
                refusals=(*inner.refusals, WORKSPACE_ROLE_REFUSED),
            ),
        )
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


_NO_AVATAR = object()


def workspace_out(workspace: Any, membership: Any, avatar: Any = _NO_AVATAR) -> dict[str, Any]:
    """A workspace as the lists show it; with ``avatar`` (its picture's URL
    or ``None``) only when the application keeps workspace pictures, so a
    response model of its own without the field still fits."""

    out = {
        "id": str(workspace.id),
        "name": workspace.name,
        "kind": workspace.kind,
        "role": WorkspaceRole(membership.role).value,
    }
    if avatar is not _NO_AVATAR:
        out["avatar"] = avatar
    return out


async def workspace_me_payload(
    db: AsyncSession,
    workspace_model: type,
    membership_model: type,
    user: Any,
    *,
    avatar_model: type | None = None,
    avatar_prefix: str = "/api",
) -> dict[str, Any]:
    """Return the workspace projection merged into ``/auth/me``; each
    workspace with its ``avatar`` URL when ``avatar_model`` is given."""

    rows = await _workspace_rows(db, workspace_model, membership_model, user)
    avatars: dict[Any, str] | None = None
    if avatar_model is not None:
        # Imported here: the pictures need the ``photos`` extra (Pillow),
        # which an application without them does not install.
        from .workspace_avatars import workspace_avatar_urls

        avatars = await workspace_avatar_urls(
            db, avatar_model, [workspace.id for workspace, _membership in rows], prefix=avatar_prefix
        )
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
        "workspaces": [
            workspace_out(workspace, membership)
            if avatars is None
            else workspace_out(workspace, membership, avatars.get(workspace.id))
            for workspace, membership in rows
        ],
        "default_workspace_id": str(default.id) if default is not None else None,
    }


def make_workspace_me_extra(
    workspace_model: type,
    membership_model: type,
    *,
    avatar_model: type | None = None,
    avatar_prefix: str = "/api",
):
    """Build the async ``AuthConfig.me_extra_fn`` workspace serializer; each
    workspace with its ``avatar`` URL when ``avatar_model`` is given."""

    async def me_extra(user: Any, db: AsyncSession) -> dict[str, Any]:
        return await workspace_me_payload(
            db,
            workspace_model,
            membership_model,
            user,
            avatar_model=avatar_model,
            avatar_prefix=avatar_prefix,
        )

    me_extra.__inator_response_model__ = WorkspaceListOut
    return me_extra


PERSONAL_WORKSPACE_NAME_MAX = 128


def default_personal_workspace_name(user: Any) -> str:
    """``"<display name or username>'s home"``, within the name column.

    The user's ``display_name`` when it has a non-blank one, else its
    ``username``; "My home" for a user with neither. A long name is cut so
    the whole fits the 128 characters of ``WorkspaceMixin.name``. "home", not
    "workspace": a switcher shows "shinji's home" whole where "shinji's
    workspace" was cut.
    """

    suffix = "'s home"
    for field in ("display_name", "username"):
        value = getattr(user, field, None)
        if isinstance(value, str) and value.strip():
            owner = value.strip()[: PERSONAL_WORKSPACE_NAME_MAX - len(suffix)]
            return f"{owner}{suffix}"
    return "My home"


def make_personal_workspace_provisioner(
    workspace_model: type,
    membership_model: type,
    name_fn: Callable[[Any], str] | None = None,
):
    """Build an idempotent after-registration personal workspace hook.

    A new personal workspace is named by ``name_fn(user)``, by default
    :func:`default_personal_workspace_name` ("casey's home"), so a
    workspace switcher shared with others tells them apart. An existing
    workspace keeps its name: the hook never renames one.
    """

    W, M = workspace_model, membership_model
    resolve_name = name_fn or default_personal_workspace_name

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
            avatar_model=cfg.avatar_model,
            avatar_prefix=cfg.avatar_prefix,
        )

    return router
