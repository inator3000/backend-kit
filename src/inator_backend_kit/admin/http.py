"""The admin routes: transport over :class:`AdminService`.

Each endpoint resolves the admin and the service and makes one service
call; the service owns the transaction and raises :class:`AdminError`
refusals, which :func:`install_admin_error_handler` renders. An account is
answered as a row with what the acting admin may do to it (``rows``), the
application's ``user_row_fn`` having its word last; the service builds it
before it commits. The admin's id is read before the service call: the
unit of work's commit or rollback expires the admin's row, and reading it
afterwards would load it.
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
    PasswordResetIn,
    PasswordResetOut,
)
from .errors import (
    ADMIN_ERROR_CATALOG,
    ADMIN_REQUIRED,
    API_TOKEN_REVOCATION_UNAVAILABLE,
    LAST_ADMIN,
    OWN_ACCOUNT,
    OWN_PASSWORD_RESET,
    SETTING_INVALID,
    USER_DELETION_REFUSED,
    USER_DELETION_UNAVAILABLE,
    USER_NOT_FOUND,
)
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

    @router.get("/users", response_model=list[AdminUserRowOut])
    async def list_users(
        admin: Any = Depends(require_admin),
        service: AdminService = Depends(admin_service),
    ) -> list[AdminUserRowOut]:
        return await service.list_users(actor_id=str(admin.id))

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
        return await service.disable_user(user_id, actor_id=str(admin.id))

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
        return await service.enable_user(user_id, actor_id=str(admin.id))

    @router.post(
        "/users/{user_id}/password-reset",
        response_model=PasswordResetOut,
        responses=_refusals(
            USER_NOT_FOUND,
            ACCOUNT_DISABLED,
            OWN_PASSWORD_RESET,
            *((API_TOKEN_REVOCATION_UNAVAILABLE,) if cfg.token_model is None else ()),
        ),
    )
    async def issue_password_reset(
        user_id: str,
        payload: PasswordResetIn | None = None,
        admin: Any = Depends(require_admin),
        service: AdminService = Depends(admin_service),
    ) -> PasswordResetOut:
        return await service.issue_password_reset(
            user_id,
            actor_id=str(admin.id),
            revoke_api_tokens=payload is not None and payload.revoke_api_tokens,
        )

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

        return await service.update_user(
            user_id, is_admin=payload.is_admin, actor_id=str(admin.id)
        )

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
