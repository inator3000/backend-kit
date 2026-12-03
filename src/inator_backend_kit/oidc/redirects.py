"""The browser's round trip to the provider: ``start`` and ``callback``.

Both answer redirects, never JSON: ``start`` sets the attempt cookie and
sends the browser to the provider; ``callback`` clears it and sends the
browser on to the application (``/`` or the attempt's ``next``, or the login
page with ``?sso_error=``; a link to the account page with ``?sso_link=``),
with a refresh cookie when it signed someone in. Each makes one service call
and turns its :class:`Redirect` into the response.
"""

from __future__ import annotations

from typing import Callable
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from .._auth_session_runtime import _BrowserAuthRuntime, session_client
from ..preferences import accept_language_locale
from ..rate_limit import SlidingWindowRateLimiter
from .service import OidcFeature, OidcService, Redirect
from .settings import SLUG_PATTERN
from .state import STATE_COOKIE_NAME, STATE_TTL, SignInAttempt, seal


def set_state_cookie(
    response: Response,
    attempt: SignInAttempt,
    key: bytes,
    callback_path: Callable[[str], str],
    secure: bool,
) -> None:
    response.set_cookie(
        STATE_COOKIE_NAME,
        seal(attempt, key),
        max_age=int(STATE_TTL.total_seconds()),
        path=callback_path(attempt.slug),
        secure=secure,
        httponly=True,
        samesite="lax",
    )


def create_redirect_router(
    feature: OidcFeature,
    runtime: _BrowserAuthRuntime,
    limiter: SlidingWindowRateLimiter,
    *,
    origin: str,
    callback_path: Callable[[str], str],
    prefix: str = "/auth",
) -> APIRouter:
    secure = runtime.config.secure
    router = APIRouter(prefix=prefix, tags=["auth", "sso"])

    def sso_service(db: AsyncSession = Depends(feature.auth.get_db)) -> OidcService:
        return feature.service(db)

    def within_budget(request: Request) -> bool:
        try:
            limiter.check(request)
        except HTTPException:
            return False
        return True

    def respond(answer: Redirect) -> Response:
        if answer.url is not None:
            response = RedirectResponse(answer.url, status_code=302)
        else:
            query = ("?" + urlencode(answer.query)) if answer.query else ""
            response = RedirectResponse(origin + answer.path + query, status_code=303)
            # The callback URL carries the code: keep it out of Referer.
            response.headers["Referrer-Policy"] = "no-referrer"
        runtime.set_private_response_headers(response)
        if answer.attempt is not None:
            set_state_cookie(response, answer.attempt, feature.state_key, callback_path, secure)
        if answer.clear_state:
            response.delete_cookie(
                STATE_COOKIE_NAME,
                path=callback_path(answer.slug),
                secure=secure,
                httponly=True,
                samesite="lax",
            )
        if answer.session is not None:
            token, expires_at = answer.session
            runtime._set_refresh_cookie(response, token, expires_at)
        return response

    @router.get("/oidc/{slug}/start", response_class=RedirectResponse, status_code=302)
    async def start(
        request: Request,
        slug: str = Path(pattern=SLUG_PATTERN),
        next: str | None = Query(default=None, max_length=2048),
        service: OidcService = Depends(sso_service),
    ) -> Response:
        if not within_budget(request):
            return respond(
                Redirect(slug, feature.oidc.login_path, {"sso_error": "rate_limited"})
            )
        return respond(await service.start(slug, next))

    @router.get("/oidc/{slug}/callback", response_class=RedirectResponse, status_code=303)
    async def callback(
        request: Request,
        slug: str = Path(pattern=SLUG_PATTERN),
        state: str | None = Query(default=None, max_length=512),
        code: str | None = Query(default=None, max_length=4096),
        error: str | None = Query(default=None, max_length=128),
        service: OidcService = Depends(sso_service),
    ) -> Response:
        return respond(
            await service.callback(
                slug,
                sealed_attempt=request.cookies.get(STATE_COOKIE_NAME),
                state=state,
                code=code,
                error=error,
                rate_limited=not within_budget(request),
                client=session_client(request),
                locale=accept_language_locale(request.headers.get("accept-language")),
            )
        )

    return router
