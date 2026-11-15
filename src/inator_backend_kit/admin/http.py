"""The admin routes: transport over :class:`AdminService`.

Each endpoint resolves the admin and the service and makes one service
call; the service owns the transaction and raises :class:`AdminError`
refusals, which :func:`install_admin_error_handler` renders. An account is
answered as a row with what the acting admin may do to it (``rows``), the
application's ``user_row_fn`` having its word last.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from .._account_state import ACCOUNT_DISABLED
from ..dependency_error_responses import (
    DependencyErrorResponse,
    declare_dependency_error_responses,
)
from ..http_error_responses import application_error_responses
from .config import (
    AdminConfig,
    AdminSettingsOut,
    AdminSettingsPatch,
    AdminUserPatch,
    AdminUserRowOut,
    PasswordResetOut,
)
from .errors import (
    ADMIN_ERROR_CATALOG,
    ADMIN_REQUIRED,
    LAST_ADMIN,
    OWN_ACCOUNT,
    SETTING_INVALID,
    USER_DELETION_REFUSED,
    USER_DELETION_UNAVAILABLE,
    USER_NOT_FOUND,
)
from .rows import admin_user_row, admin_user_rows
from .service import AdminService, check_admin_user_model

_ADMIN_REQUIRED = DependencyErrorResponse(
    403, "The caller is not an admin", codes=(ADMIN_REQUIRED,)
)


def _refusals(*codes: str) -> dict[int | str, dict[str, Any]]:
    return application_error_responses(ADMIN_ERROR_CATALOG, *codes)


def create_admin_router(cfg: AdminConfig, *, prefix: str = "/admin") -> APIRouter:
    check_admin_user_model(cfg.user_model)
    router = APIRouter(prefix=prefix, tags=["admin"])

    async def require_admin(user: Any = Depends(cfg.get_current_user)) -> Any:
        if not getattr(user, "is_admin", False):
            raise HTTPException(
                403, {"code": ADMIN_REQUIRED, "message": "Only an admin may do this"}
            )
        return user

    declare_dependency_error_responses(require_admin, _ADMIN_REQUIRED)

    def admin_service(
        _admin: Any = Depends(require_admin),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> AdminService:
        return AdminService.for_session(cfg, db)

    deletes = cfg.delete_user_fn is not None

    # The admin's id is read before the service's unit of work: its commit
    # or rollback expires the admin's row, and reading it then would load.
    def row(user: Any, admin_id: str) -> AdminUserRowOut:
        # After a command: the last enabled admin is only ever the admin's own row.
        return admin_user_row(
            user, actor_id=admin_id, deletes=deletes, user_row_fn=cfg.user_row_fn
        )

    @router.get("/users", response_model=list[AdminUserRowOut])
    async def list_users(
        admin: Any = Depends(require_admin),
        service: AdminService = Depends(admin_service),
    ) -> list[AdminUserRowOut]:
        admin_id = str(admin.id)
        return admin_user_rows(
            await service.list_users(),
            actor_id=admin_id,
            deletes=deletes,
            user_row_fn=cfg.user_row_fn,
        )

    @router.post(
        "/users/{user_id}/disable",
        response_model=AdminUserRowOut,
        responses=_refusals(USER_NOT_FOUND, LAST_ADMIN, OWN_ACCOUNT),
    )
    async def disable_user(
        user_id: str,
        admin: Any = Depends(require_admin),
        service: AdminService = Depends(admin_service),
    ) -> AdminUserRowOut:
        admin_id = str(admin.id)
        return row(await service.disable_user(user_id, actor_id=admin_id), admin_id)

    @router.post(
        "/users/{user_id}/enable",
        response_model=AdminUserRowOut,
        responses=_refusals(USER_NOT_FOUND),
    )
    async def enable_user(
        user_id: str,
        admin: Any = Depends(require_admin),
        service: AdminService = Depends(admin_service),
    ) -> AdminUserRowOut:
        admin_id = str(admin.id)
        return row(await service.enable_user(user_id), admin_id)

    @router.post(
        "/users/{user_id}/password-reset",
        response_model=PasswordResetOut,
        responses=_refusals(USER_NOT_FOUND, ACCOUNT_DISABLED),
    )
    async def issue_password_reset(
        user_id: str,
        service: AdminService = Depends(admin_service),
    ) -> PasswordResetOut:
        return await service.issue_password_reset(user_id)

    @router.patch(
        "/users/{user_id}",
        response_model=AdminUserRowOut,
        responses=_refusals(USER_NOT_FOUND, LAST_ADMIN, OWN_ACCOUNT),
    )
    async def update_user(
        user_id: str,
        payload: AdminUserPatch,
        admin: Any = Depends(require_admin),
        service: AdminService = Depends(admin_service),
    ) -> AdminUserRowOut:
        """Make an account an admin or take the role (not one's own)."""

        admin_id = str(admin.id)
        user = await service.update_user(
            user_id, is_admin=payload.is_admin, actor_id=admin_id
        )
        return row(user, admin_id)

    @router.delete(
        "/users/{user_id}",
        status_code=204,
        response_class=Response,
        responses=_refusals(
            USER_NOT_FOUND,
            USER_DELETION_UNAVAILABLE,
            USER_DELETION_REFUSED,
            LAST_ADMIN,
            OWN_ACCOUNT,
        ),
    )
    async def delete_user(
        user_id: str,
        admin: Any = Depends(require_admin),
        service: AdminService = Depends(admin_service),
    ) -> None:
        return await service.delete_user(user_id, actor_id=admin.id)

    @router.get("/settings", response_model=AdminSettingsOut)
    async def read_settings(
        service: AdminService = Depends(admin_service),
    ) -> AdminSettingsOut:
        return await service.read_settings()

    @router.patch(
        "/settings",
        response_model=AdminSettingsOut,
        responses=_refusals(SETTING_INVALID),
    )
    async def update_settings(
        payload: AdminSettingsPatch,
        service: AdminService = Depends(admin_service),
    ) -> AdminSettingsOut:
        return await service.update_settings(payload)

    return router
