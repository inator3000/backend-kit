"""The single sign-on JSON routes: transport over :class:`OidcService`.

``create_oidc_routers(oidc, auth)`` returns three routers for the
application's API prefix, next to the auth router built from the same
``AuthConfig``:

Under ``/auth`` (this module):

- ``GET  /sign-in-options``: what the login page offers (anyone).
- ``GET  /sign-in-methods``: the caller's password and identities.
- ``POST /oidc/{slug}/link``: with the current password, an authorization URL
  whose callback links the identity to the caller.
- ``POST /identities/{id}/unlink``: with the current password.
- ``POST /password/remove``: with the current password, the caller's account
  goes without one (an admin's reset code gives it one again).

Under ``/auth`` (``redirects``): ``GET /oidc/{slug}/start`` and
``GET /oidc/{slug}/callback``, the browser's round trip to the provider.

Under ``/admin`` (admins only, this module):

- ``GET  /sso``: what the environment configured (``settings``), read only.
- ``POST /sso/test``: fetch the provider's discovery document and keys, and
  check it signs ID tokens with an asymmetric algorithm.

Each endpoint checks what belongs to the request (the browser's Origin, the
sign-in budget, the admin role) and makes one service call; refusals are
:class:`SsoError` (``errors``), rendered by :func:`install_sso_error_handler`.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from .._auth_session_runtime import _BrowserAuthRuntime
from ..auth import LOGIN_RATE_LIMITED, AuthConfig, _check_limit, cleanup_browser_sessions
from ..dependency_error_responses import (
    DependencyErrorResponse,
    declare_dependency_error_responses,
)
from ..http_error_responses import application_error_responses
from ..ids import entity_id_parser_for_model
from ..rate_limit import SlidingWindowRateLimiter
from .config import OidcConfig, password_login_policy_for
from .contracts import (
    AdminSsoOut,
    AdminSsoTestOut,
    AuthorizeUrlOut,
    PasswordConfirmIn,
    SignInMethodsOut,
    SignInOptionsOut,
)
from .errors import (
    ADMIN_REQUIRED,
    CURRENT_PASSWORD_INVALID,
    IDENTITY_NOT_FOUND,
    LAST_SIGN_IN_METHOD,
    SSO_ALREADY_LINKED,
    SSO_ERROR_CATALOG,
    SSO_NOT_CONFIGURED,
    SSO_PROVIDER_ERROR,
)
from .pictures import PictureFetcher, PictureSync, has_picture_columns
from .provider import OidcProviderClient
from .settings import SLUG_PATTERN
from .redirects import create_redirect_router, set_state_cookie
from .service import OidcFeature, OidcService
from .state import state_signing_key

logger = logging.getLogger(__name__)

_ADMIN_REQUIRED = DependencyErrorResponse(
    403, "The caller is not an admin", codes=(ADMIN_REQUIRED,)
)


def _refusals(*codes: str) -> dict[int | str, dict[str, Any]]:
    return application_error_responses(SSO_ERROR_CATALOG, *codes)


def _picture_sync(oidc: OidcConfig) -> PictureSync | None:
    """The provider's picture as the avatar, when switched on and the
    application has both tables for it."""

    if not oidc.sync_picture or oidc.avatar_model is None:
        return None
    if not has_picture_columns(oidc.identity_model):
        logger.info(
            "SSO pictures are not stored as avatars: %s has no OidcIdentityPictureMixin",
            oidc.identity_model.__name__,
        )
        return None
    return PictureSync(
        avatar_model=oidc.avatar_model,
        identity_model=oidc.identity_model,
        fetcher=PictureFetcher(
            policy=oidc.picture_policy,
            allow_http=oidc.picture_allow_http,
            timeout_seconds=oidc.picture_timeout_seconds,
            max_bytes=oidc.picture_max_bytes,
        ),
    )


def create_oidc_routers(
    oidc: OidcConfig,
    auth: AuthConfig,
    *,
    auth_prefix: str = "/auth",
    admin_prefix: str = "/admin",
) -> tuple[APIRouter, APIRouter, APIRouter]:
    browser = auth.browser_session
    if browser is None or browser.session_model is None:
        raise ValueError("single sign-on needs AuthConfig.browser_session")
    if browser.public_origin is None:
        raise ValueError(
            "single sign-on needs BrowserSessionConfig.public_origin "
            "(BROWSER_SESSION_PUBLIC_ORIGIN): the redirect URI is built from it"
        )
    U = auth.user_model
    runtime = _BrowserAuthRuntime(
        config=browser,
        security=auth.security,
        session_model=browser.session_model,
        user_model=U,
        parse_user_id=entity_id_parser_for_model(U, auth.id_parser),
        parse_session_id=entity_id_parser_for_model(browser.session_model),
        get_db=auth.get_db,
        cleanup_sessions=cleanup_browser_sessions,
        refresh_token_max_length=4096,
    )
    origin = browser.public_origin.rstrip("/")
    api_prefix = oidc.api_prefix.rstrip("/")

    def callback_path(slug: str) -> str:
        return f"{api_prefix}{auth_prefix}/oidc/{slug}/callback"

    feature = OidcFeature(
        oidc=oidc,
        auth=auth,
        policy=auth.password_login_policy or password_login_policy_for(oidc, U),
        provider=OidcProviderClient(
            transport=oidc.transport, clock=oidc.clock, allow_insecure=oidc.allow_insecure_issuer
        ),
        new_session=runtime.new_session,
        state_key=state_signing_key(auth.security.secret),
        redirect_uri=lambda slug: origin + callback_path(slug),
        start_url=lambda slug: f"{api_prefix}{auth_prefix}/oidc/{slug}/start",
        pictures=_picture_sync(oidc),
    )
    limiter = auth.login_limiter or SlidingWindowRateLimiter(
        limit=auth.login_rate_limit_per_minute or 30,
        window_seconds=60.0,
        max_keys=auth.registration_rate_limit_max_clients,
        key_resolver=auth.rate_limit_client_key,
        detail="Too many login attempts",
    )

    def sso_service(db: AsyncSession = Depends(auth.get_db)) -> OidcService:
        return feature.service(db)

    def password_request(request: Request) -> None:
        """A browser request within the sign-in budget (it checks a password)."""

        runtime.validate_request(request)
        _check_limit(limiter, request, LOGIN_RATE_LIMITED, "Too many attempts")

    auth_router = APIRouter(prefix=auth_prefix, tags=["auth", "sso"])
    admin_router = APIRouter(prefix=admin_prefix, tags=["admin", "sso"])

    @auth_router.get("/sign-in-options", response_model=SignInOptionsOut)
    async def sign_in_options(service: OidcService = Depends(sso_service)) -> SignInOptionsOut:
        return await service.sign_in_options()

    @auth_router.get("/sign-in-methods", response_model=SignInMethodsOut)
    async def sign_in_methods(
        user: Any = Depends(auth.get_current_user),
        service: OidcService = Depends(sso_service),
    ) -> SignInMethodsOut:
        return await service.sign_in_methods(user.id)

    @auth_router.post(
        "/oidc/{slug}/link",
        response_model=AuthorizeUrlOut,
        responses=_refusals(
            CURRENT_PASSWORD_INVALID, SSO_NOT_CONFIGURED, SSO_ALREADY_LINKED, SSO_PROVIDER_ERROR
        ),
    )
    async def link(
        payload: PasswordConfirmIn,
        request: Request,
        response: Response,
        slug: str = Path(pattern=SLUG_PATTERN),
        user: Any = Depends(auth.get_current_user),
        service: OidcService = Depends(sso_service),
    ) -> AuthorizeUrlOut:
        password_request(request)
        started = await service.start_link(user.id, slug, payload.current_password)
        runtime.set_private_response_headers(response)
        set_state_cookie(response, started.attempt, feature.state_key, callback_path, browser.secure)
        return started.answer

    @auth_router.post(
        "/identities/{identity_id}/unlink",
        response_model=SignInMethodsOut,
        responses=_refusals(CURRENT_PASSWORD_INVALID, IDENTITY_NOT_FOUND, LAST_SIGN_IN_METHOD),
    )
    async def unlink(
        identity_id: str,
        payload: PasswordConfirmIn,
        request: Request,
        user: Any = Depends(auth.get_current_user),
        service: OidcService = Depends(sso_service),
    ) -> SignInMethodsOut:
        password_request(request)
        return await service.unlink(user.id, identity_id, payload.current_password)

    @auth_router.post(
        "/password/remove",
        response_model=SignInMethodsOut,
        responses=_refusals(CURRENT_PASSWORD_INVALID, LAST_SIGN_IN_METHOD),
    )
    async def remove_password(
        payload: PasswordConfirmIn,
        request: Request,
        user: Any = Depends(auth.get_current_user),
        service: OidcService = Depends(sso_service),
    ) -> SignInMethodsOut:
        password_request(request)
        return await service.remove_password(user.id, payload.current_password)

    async def require_admin(user: Any = Depends(auth.get_current_user)) -> Any:
        if not getattr(user, "is_admin", False):
            raise HTTPException(403, {"code": ADMIN_REQUIRED, "message": "Only an admin may do this"})
        return user

    declare_dependency_error_responses(require_admin, _ADMIN_REQUIRED)

    @admin_router.get("/sso", response_model=AdminSsoOut)
    async def read_sso(
        _admin: Any = Depends(require_admin), service: OidcService = Depends(sso_service)
    ) -> AdminSsoOut:
        return await service.admin_status()

    @admin_router.post("/sso/test", response_model=AdminSsoTestOut)
    async def test_sso(
        _admin: Any = Depends(require_admin), service: OidcService = Depends(sso_service)
    ) -> AdminSsoTestOut:
        return await service.admin_test()

    redirect_router = create_redirect_router(
        feature, runtime, limiter, origin=origin, callback_path=callback_path, prefix=auth_prefix
    )
    return auth_router, redirect_router, admin_router
