"""The single sign-on routes: sign in, link, unlink, and the admin's settings.

``create_oidc_routers(oidc, auth)`` returns two routers for the application's
API prefix, next to the auth router built from the same ``AuthConfig``:

Under ``/auth``:

- ``GET  /sign-in-options``: what the login page offers (anyone).
- ``GET  /oidc/{slug}/start?next=``: set the attempt cookie, go to the provider.
- ``GET  /oidc/{slug}/callback``: back from the provider; signs in (or links,
  or registers) and sends the browser on to the application with a 303.
- ``GET  /sign-in-methods``: the caller's password and identities.
- ``POST /oidc/{slug}/link``: with the current password, an authorization URL
  whose callback links the identity to the caller.
- ``POST /identities/{id}/unlink``: with the current password.
- ``PUT  /password-login``: the caller's own password sign-in, on or off.

Under ``/admin`` (admins only):

- ``GET / PATCH /sso``: provider, auto-registration, instance password sign-in.
- ``POST /sso/test``: fetch a provider's discovery document and keys.

The lockout guard: nobody is left without a way in. A way in is a password
the account has, with password sign-in on for the account and the instance,
or a linked identity at the enabled provider's issuer. Unlinking, switching
one's password off, and the admin's switches are refused (409) when they
would leave the caller none; an admin switching instance password sign-in
off must have an identity at the enabled provider. ``PASSWORD_LOGIN_BREAK_GLASS``
(``password_login``) is the admins' way back when the provider is down.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .._account_state import is_account_disabled
from .._auth_models import USERNAME_MAX_LENGTH, USERNAME_PATTERN
from .._auth_session_runtime import _BrowserAuthRuntime
from ..auth import AuthConfig, _check_limit, _coded_http_error, cleanup_browser_sessions
from ..bootstrap import has_users
from ..ids import entity_id_parser_for_model
from ..password_login import (
    NO_PASSWORD,
    PasswordLoginPolicy,
    has_password,
    write_password_login,
)
from ..rate_limit import SlidingWindowRateLimiter
from ..security import verify_password
from .provider import OidcError, OidcProviderClient, VerifiedIdentity
from .settings import (
    ProviderSettings,
    provider_settings_problem,
    read_provider,
    read_registration,
    write_provider,
    write_registration,
)
from .state import (
    STATE_COOKIE_NAME,
    STATE_TTL,
    ConsumedStates,
    SignInAttempt,
    seal,
    state_signing_key,
    states_match,
    unseal,
)

CLIENT_SECRET_ENV = "OIDC_CLIENT_SECRET"
# detail.code of the JSON refusals below.
CURRENT_PASSWORD_INVALID = "current_password_invalid"
LAST_SIGN_IN_METHOD = "last_sign_in_method"
SSO_NOT_CONFIGURED = "sso_not_configured"
SSO_ALREADY_LINKED = "sso_already_linked"
SSO_SETTING_INVALID = "sso_setting_invalid"
PASSWORD_LOGIN_LOCKOUT = "password_login_lockout"
IDENTITY_NOT_FOUND = "identity_not_found"
ADMIN_REQUIRED = "admin_required"
SIGN_IN_RATE_LIMITED = "login_rate_limited"

logger = logging.getLogger(__name__)


@dataclass
class OidcConfig:
    """What single sign-on needs besides the ``AuthConfig``.

    identity_model:   the application's ``*OidcIdentityMixin`` model.
    client_secret:    the confidential client's secret (``OIDC_CLIENT_SECRET``);
                      None makes a public client that proves itself by PKCE.
    api_prefix:       where the application mounts the kit's routers; the
                      redirect URI is ``public_origin + api_prefix +
                      /auth/oidc/<slug>/callback``.
    login_path:       the SPA's sign-in page, told ``?sso_error=<code>``.
    account_path:     the SPA's account settings, told ``?sso_link=<code>``.
    transport:        an ``httpx`` transport for the provider (tests pass the
                      fake provider of ``inator_backend_kit.oidc.testing``).
    allow_insecure_issuer:
                      accept ``http://`` issuers (local development only).
    """

    identity_model: type
    client_secret: str | None = None
    api_prefix: str = "/api"
    login_path: str = "/login"
    account_path: str = "/settings/account"
    transport: httpx.AsyncBaseTransport | None = None
    allow_insecure_issuer: bool = False
    clock: Callable[[], float] = time.time


def oidc_config_from_env(identity_model: type, **overrides: Any) -> OidcConfig:
    """``OidcConfig`` with the client secret from ``OIDC_CLIENT_SECRET``."""

    secret = os.environ.get(CLIENT_SECRET_ENV, "").strip() or None
    return OidcConfig(identity_model=identity_model, client_secret=secret, **overrides)


class _PasswordConfirmIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=72)


class _PasswordLoginIn(_PasswordConfirmIn):
    enabled: bool


class _ProviderIn(BaseModel):
    slug: str = Field(max_length=32)
    label: str = Field(max_length=64)
    issuer: str = Field(max_length=512)
    client_id: str = Field(max_length=255)
    enabled: bool = False


class _AdminSsoPatch(BaseModel):
    provider: Optional[_ProviderIn] = None
    registration: Optional[bool] = None
    password_login: Optional[bool] = None


class _AdminSsoTestIn(BaseModel):
    issuer: str = Field(max_length=512)


class SignInProviderOut(BaseModel):
    slug: str
    label: str
    start_url: str


class SignInOptionsOut(BaseModel):
    password_login: bool
    providers: list[SignInProviderOut]


class IdentityOut(BaseModel):
    id: str
    provider: str
    label: str
    email: Optional[str]
    created_at: Optional[datetime]
    last_login_at: Optional[datetime]
    can_unlink: bool


class SignInMethodsOut(BaseModel):
    has_password: bool
    # The account's own switch, and the instance's.
    password_login: bool
    password_login_instance: bool
    can_disable_password: bool
    identities: list[IdentityOut]
    # The providers one may link (enabled, not linked yet).
    linkable: list[SignInProviderOut]


class AdminSsoProviderOut(BaseModel):
    slug: str
    label: str
    issuer: str
    client_id: str
    enabled: bool


class AdminSsoOut(BaseModel):
    provider: Optional[AdminSsoProviderOut]
    client_secret_set: bool
    redirect_uri: str
    registration: bool
    password_login: bool
    # Why password sign-in cannot be switched off now; None when it can.
    password_login_lockout: Optional[str]


class AdminSsoTestOut(BaseModel):
    ok: bool
    issuer: str
    algorithms: list[str] = []
    error: Optional[str] = None


def safe_next_path(value: str | None) -> str:
    """A same-origin path to land on after sign-in; ``/`` for anything else."""

    if (
        not value
        or len(value) > 512
        or not value.startswith("/")
        or value.startswith(("//", "/\\"))
        or any(ch in value for ch in "\\\r\n\t")
        or any(ord(ch) < 0x20 for ch in value)
    ):
        return "/"
    return value


def _username_candidates(identity: VerifiedIdentity) -> list[str]:
    """Usernames to try for an account made by sign-on, best first."""

    raw = identity.preferred_username or (identity.email or "").split("@")[0]
    base = re.sub(r"[^a-z0-9._-]+", "-", raw.strip().lower())
    base = re.sub(r"^[^a-z0-9]+|[^a-z0-9]+$", "", base)[: USERNAME_MAX_LENGTH - 4]
    candidates: list[str] = []
    if len(base) >= 2 and re.fullmatch(USERNAME_PATTERN, base):
        candidates.append(base)
        candidates.extend(f"{base}-{n}" for n in range(2, 10))
    candidates.extend(f"user-{secrets.token_hex(3)}" for _ in range(3))
    return candidates


def create_oidc_routers(
    oidc: OidcConfig,
    auth: AuthConfig,
    *,
    auth_prefix: str = "/auth",
    admin_prefix: str = "/admin",
) -> tuple[APIRouter, APIRouter]:
    browser = auth.browser_session
    if browser is None or browser.session_model is None:
        raise ValueError("single sign-on needs AuthConfig.browser_session")
    if browser.public_origin is None:
        raise ValueError(
            "single sign-on needs BrowserSessionConfig.public_origin "
            "(BROWSER_SESSION_PUBLIC_ORIGIN): the redirect URI is built from it"
        )
    Setting = auth.setting_model
    if Setting is None:
        raise ValueError("single sign-on needs AuthConfig.setting_model")
    policy = auth.password_login_policy or PasswordLoginPolicy(setting_model=Setting)
    U = auth.user_model
    Identity = oidc.identity_model
    parse_user_id = entity_id_parser_for_model(U, auth.id_parser)
    parse_identity_id = entity_id_parser_for_model(Identity)
    runtime = _BrowserAuthRuntime(
        config=browser,
        security=auth.security,
        session_model=browser.session_model,
        user_model=U,
        parse_user_id=parse_user_id,
        parse_session_id=entity_id_parser_for_model(browser.session_model),
        get_db=auth.get_db,
        cleanup_sessions=cleanup_browser_sessions,
        refresh_token_max_length=4096,
    )
    origin = browser.public_origin.rstrip("/")
    api_prefix = oidc.api_prefix.rstrip("/")
    state_key = state_signing_key(auth.security.secret)
    consumed = ConsumedStates()
    client = OidcProviderClient(transport=oidc.transport, clock=oidc.clock)
    limiter = auth.login_limiter or SlidingWindowRateLimiter(
        limit=auth.login_rate_limit_per_minute or 30,
        window_seconds=60.0,
        max_keys=auth.registration_rate_limit_max_clients,
        key_resolver=auth.rate_limit_client_key,
        detail="Too many login attempts",
    )

    def callback_path(slug: str) -> str:
        return f"{api_prefix}{auth_prefix}/oidc/{slug}/callback"

    def redirect_uri(slug: str) -> str:
        return origin + callback_path(slug)

    def provider_out(p: ProviderSettings) -> SignInProviderOut:
        return SignInProviderOut(
            slug=p.slug,
            label=p.label,
            start_url=f"{api_prefix}{auth_prefix}/oidc/{p.slug}/start",
        )

    def spa_redirect(path: str, **query: str) -> RedirectResponse:
        target = origin + path + (("?" + urlencode(query)) if query else "")
        response = RedirectResponse(target, status_code=303)
        runtime.set_private_response_headers(response)
        # The callback URL carries the code: keep it out of Referer.
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def set_state_cookie(response: Response, attempt: SignInAttempt) -> None:
        response.set_cookie(
            STATE_COOKIE_NAME,
            seal(attempt, state_key),
            max_age=int(STATE_TTL.total_seconds()),
            path=callback_path(attempt.slug),
            secure=browser.secure,
            httponly=True,
            samesite="lax",
        )

    def clear_state_cookie(response: Response, slug: str) -> None:
        response.delete_cookie(
            STATE_COOKIE_NAME,
            path=callback_path(slug),
            secure=browser.secure,
            httponly=True,
            samesite="lax",
        )

    async def enabled_provider(db: AsyncSession, slug: str | None = None) -> ProviderSettings | None:
        provider = await read_provider(db, Setting)
        if provider is None or not provider.enabled:
            return None
        if slug is not None and provider.slug != slug:
            return None
        return provider

    async def identities_of(db: AsyncSession, user_id: Any) -> list[Any]:
        return list(
            (
                await db.execute(
                    select(Identity)
                    .where(Identity.user_id == user_id)
                    .order_by(Identity.created_at, Identity.id)
                )
            ).scalars()
        )

    def ways_in(
        user: Any,
        identities: list[Any],
        provider: ProviderSettings | None,
        *,
        instance_password: bool,
        password_disabled: bool | None = None,
    ) -> tuple[bool, bool]:
        disabled = user.password_login_disabled if password_disabled is None else password_disabled
        password = has_password(user) and instance_password and not disabled
        sso = provider is not None and any(i.issuer == provider.issuer for i in identities)
        return password, sso

    async def confirm_password(
        request: Request, db: AsyncSession, user: Any, password: str
    ) -> Any:
        """Check the caller's password; the caller's row, loaded afresh."""

        runtime.validate_request(request)
        _check_limit(limiter, request, SIGN_IN_RATE_LIMITED, "Too many attempts")
        user_id, stored = user.id, user.password_hash or NO_PASSWORD
        # Release the connection before bcrypt, as /auth/login does.
        await db.rollback()
        valid = bool(stored) and await auth.password_work_limiter.run(
            verify_password, password, stored
        )
        if not valid:
            raise _coded_http_error(
                400, CURRENT_PASSWORD_INVALID, "The current password is incorrect"
            )
        fresh = await db.get(U, user_id, populate_existing=True)
        if fresh is None:
            raise HTTPException(401, "User not found")
        return fresh

    async def methods_out(db: AsyncSession, user: Any) -> SignInMethodsOut:
        provider = await enabled_provider(db)
        instance_password = await policy.instance_enabled(db)
        identities = await identities_of(db, user.id)
        out: list[IdentityOut] = []
        for identity in identities:
            rest = [i for i in identities if i.id != identity.id]
            password, sso = ways_in(user, rest, provider, instance_password=instance_password)
            out.append(
                IdentityOut(
                    id=str(identity.id),
                    provider=identity.provider,
                    label=(
                        provider.label
                        if provider is not None and provider.issuer == identity.issuer
                        else identity.provider
                    ),
                    email=identity.email,
                    created_at=identity.created_at,
                    last_login_at=identity.last_login_at,
                    can_unlink=password or sso,
                )
            )
        _, sso = ways_in(user, identities, provider, instance_password=instance_password)
        linked_issuers = {i.issuer for i in identities}
        return SignInMethodsOut(
            has_password=has_password(user),
            password_login=not user.password_login_disabled,
            password_login_instance=instance_password,
            can_disable_password=sso,
            identities=out,
            linkable=(
                [provider_out(provider)]
                if provider is not None and provider.issuer not in linked_issuers
                else []
            ),
        )

    auth_router = APIRouter(prefix=auth_prefix, tags=["auth", "sso"])
    admin_router = APIRouter(prefix=admin_prefix, tags=["admin", "sso"])

    @auth_router.get("/sign-in-options", response_model=SignInOptionsOut)
    async def sign_in_options(db: AsyncSession = Depends(auth.get_db)) -> SignInOptionsOut:
        provider = await enabled_provider(db)
        instance_password = await policy.instance_enabled(db)
        await db.rollback()
        return SignInOptionsOut(
            password_login=instance_password or policy.break_glass,
            providers=[provider_out(provider)] if provider is not None else [],
        )

    @auth_router.get("/oidc/{slug}/start", response_class=RedirectResponse, status_code=302)
    async def start(
        slug: str,
        request: Request,
        next: str | None = Query(default=None, max_length=2048),
        db: AsyncSession = Depends(auth.get_db),
    ) -> Response:
        try:
            limiter.check(request)
        except HTTPException:
            return spa_redirect(oidc.login_path, sso_error="rate_limited")
        provider = await enabled_provider(db, slug)
        await db.rollback()
        if provider is None:
            return spa_redirect(oidc.login_path, sso_error="not_configured")
        try:
            discovery = await client.discover(provider.issuer)
        except OidcError as exc:
            logger.warning("SSO start (%s): %s", provider.issuer, exc.reason)
            return spa_redirect(oidc.login_path, sso_error=exc.code)
        attempt = SignInAttempt.new(slug=slug, next_path=safe_next_path(next))
        response = RedirectResponse(
            client.authorization_url(
                discovery, provider, redirect_uri=redirect_uri(slug),
                state=attempt.state, nonce=attempt.nonce,
                code_verifier=attempt.code_verifier,
            ),
            status_code=302,
        )
        runtime.set_private_response_headers(response)
        set_state_cookie(response, attempt)
        return response

    async def _sign_in(db: AsyncSession, user_id: Any, response: Response) -> None:
        token, expires_at = await runtime.new_session(user_id, db)
        await db.commit()
        runtime._set_refresh_cookie(response, token, expires_at)

    async def _register(
        db: AsyncSession, provider: ProviderSettings, identity: VerifiedIdentity
    ) -> Any | None:
        """A new account for ``identity`` (no commit); None when none can be made."""

        if not await has_users(db, U):
            # The first account still registers with BOOTSTRAP_CODE.
            return None
        email = None
        if identity.email_verified and identity.email and hasattr(U, "email"):
            taken = (
                await db.execute(
                    select(U.id).where(func.lower(U.email) == identity.email.lower()).limit(1)
                )
            ).first()
            # Never joined to that account: the new one just goes without.
            email = None if taken else identity.email
        for username in _username_candidates(identity):
            exists = (
                await db.execute(
                    select(U.id).where(func.lower(func.trim(U.username)) == username).limit(1)
                )
            ).first()
            if exists:
                continue
            kwargs: dict[str, Any] = {"username": username, "password_hash": NO_PASSWORD}
            if email is not None:
                kwargs["email"] = email
            user = U(**kwargs)
            db.add(user)
            await db.flush()
            if auth.after_register_fn is not None:
                await auth.after_register_fn(user, db)
            return user
        return None

    @auth_router.get("/oidc/{slug}/callback", response_class=RedirectResponse, status_code=303)
    async def callback(
        slug: str,
        request: Request,
        state: str | None = Query(default=None, max_length=512),
        code: str | None = Query(default=None, max_length=4096),
        error: str | None = Query(default=None, max_length=128),
        db: AsyncSession = Depends(auth.get_db),
    ) -> Response:
        attempt = unseal(request.cookies.get(STATE_COOKIE_NAME), state_key)
        linking = attempt is not None and attempt.intent == "link"

        def fail(reason_code: str) -> Response:
            response = (
                spa_redirect(oidc.account_path, sso_link=reason_code)
                if linking
                else spa_redirect(oidc.login_path, sso_error=reason_code)
            )
            clear_state_cookie(response, slug)
            return response

        if (
            attempt is None
            or attempt.slug != slug
            or not states_match(attempt.state, state)
            or not consumed.consume(attempt.state)
        ):
            return fail("state_invalid")
        if error is not None:
            return fail("cancelled" if error == "access_denied" else "provider_error")
        if not code:
            return fail("provider_error")
        try:
            limiter.check(request)
        except HTTPException:
            return fail("rate_limited")
        provider = await enabled_provider(db, slug)
        await db.rollback()
        if provider is None:
            return fail("not_configured")
        try:
            discovery = await client.discover(provider.issuer)
            id_token = await client.exchange_code(
                discovery, provider, client_secret=oidc.client_secret, code=code,
                redirect_uri=redirect_uri(slug), code_verifier=attempt.code_verifier,
            )
            verified = await client.verify_id_token(
                discovery, provider, id_token, nonce=attempt.nonce
            )
        except OidcError as exc:
            logger.warning("SSO callback (%s): %s", provider.issuer, exc.reason)
            return fail(exc.code)

        now = datetime.fromtimestamp(oidc.clock(), timezone.utc)
        linked = (
            await db.execute(
                select(Identity).where(
                    Identity.issuer == verified.issuer, Identity.subject == verified.subject
                )
            )
        ).scalar_one_or_none()

        if attempt.intent == "link":
            try:
                owner_id = parse_user_id(attempt.user_id)
            except Exception:
                return fail("state_invalid")
            owner = await db.get(U, owner_id)
            if owner is None or is_account_disabled(owner):
                await db.rollback()
                return fail("account_disabled")
            if linked is not None:
                outcome = "linked" if linked.user_id == owner.id else "identity_in_use"
                await db.rollback()
                return fail(outcome)
            if any(i.issuer == verified.issuer for i in await identities_of(db, owner.id)):
                await db.rollback()
                return fail("already_linked")
            db.add(Identity(
                user_id=owner.id, provider=provider.slug, issuer=verified.issuer,
                subject=verified.subject, email=verified.email,
            ))
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                return fail("identity_in_use")
            response = spa_redirect(oidc.account_path, sso_link="linked")
            clear_state_cookie(response, slug)
            return response

        if linked is not None:
            user = await db.get(U, linked.user_id)
            if user is None or is_account_disabled(user):
                await db.rollback()
                return fail("account_disabled")
            linked.last_login_at = now
            if verified.email is not None:
                linked.email = verified.email
        else:
            if not await read_registration(db, Setting):
                await db.rollback()
                return fail("not_linked")
            try:
                user = await _register(db, provider, verified)
                if user is None:
                    await db.rollback()
                    return fail("registration_unavailable")
                db.add(Identity(
                    user_id=user.id, provider=provider.slug, issuer=verified.issuer,
                    subject=verified.subject, email=verified.email, last_login_at=now,
                ))
                await db.flush()
            except IntegrityError:
                # A concurrent first sign-in of the same identity, or a name taken meanwhile.
                await db.rollback()
                return fail("registration_unavailable")
        response = spa_redirect(attempt.next_path)
        clear_state_cookie(response, slug)
        await _sign_in(db, user.id, response)
        return response

    @auth_router.get("/sign-in-methods", response_model=SignInMethodsOut)
    async def sign_in_methods(
        user: Any = Depends(auth.get_current_user),
        db: AsyncSession = Depends(auth.get_db),
    ) -> SignInMethodsOut:
        out = await methods_out(db, user)
        await db.rollback()
        return out

    @auth_router.post("/oidc/{slug}/link")
    async def link(
        slug: str,
        payload: _PasswordConfirmIn,
        request: Request,
        response: Response,
        user: Any = Depends(auth.get_current_user),
        db: AsyncSession = Depends(auth.get_db),
    ) -> dict[str, str]:
        user = await confirm_password(request, db, user, payload.current_password)
        user_id = user.id
        provider = await enabled_provider(db, slug)
        if provider is None:
            await db.rollback()
            raise _coded_http_error(404, SSO_NOT_CONFIGURED, "Single sign-on is not set up")
        if any(i.issuer == provider.issuer for i in await identities_of(db, user_id)):
            await db.rollback()
            raise _coded_http_error(
                409, SSO_ALREADY_LINKED, f"Your account is already linked to {provider.label}"
            )
        await db.rollback()
        try:
            discovery = await client.discover(provider.issuer)
        except OidcError as exc:
            logger.warning("SSO link (%s): %s", provider.issuer, exc.reason)
            raise _coded_http_error(
                502, "sso_provider_error", f"{provider.label} could not be reached"
            ) from exc
        attempt = SignInAttempt.new(
            slug=slug, intent="link", user_id=str(user_id), next_path=oidc.account_path
        )
        runtime.set_private_response_headers(response)
        set_state_cookie(response, attempt)
        return {
            "authorize_url": client.authorization_url(
                discovery, provider, redirect_uri=redirect_uri(slug),
                state=attempt.state, nonce=attempt.nonce,
                code_verifier=attempt.code_verifier,
            )
        }

    @auth_router.post("/identities/{identity_id}/unlink", response_model=SignInMethodsOut)
    async def unlink(
        identity_id: str,
        payload: _PasswordConfirmIn,
        request: Request,
        user: Any = Depends(auth.get_current_user),
        db: AsyncSession = Depends(auth.get_db),
    ) -> SignInMethodsOut:
        user = await confirm_password(request, db, user, payload.current_password)
        try:
            parsed = parse_identity_id(identity_id)
        except Exception:
            parsed = None
        identities = await identities_of(db, user.id)
        target = next((i for i in identities if i.id == parsed), None)
        if target is None:
            await db.rollback()
            raise _coded_http_error(404, IDENTITY_NOT_FOUND, "No such linked sign-in")
        rest = [i for i in identities if i.id != target.id]
        password, sso = ways_in(
            user, rest, await enabled_provider(db),
            instance_password=await policy.instance_enabled(db),
        )
        if not (password or sso):
            await db.rollback()
            raise _coded_http_error(
                409, LAST_SIGN_IN_METHOD,
                "This is your only way to sign in: switch password sign-in on first",
            )
        await db.delete(target)
        await db.commit()
        out = await methods_out(db, user)
        await db.rollback()
        return out

    @auth_router.put("/password-login", response_model=SignInMethodsOut)
    async def password_login(
        payload: _PasswordLoginIn,
        request: Request,
        user: Any = Depends(auth.get_current_user),
        db: AsyncSession = Depends(auth.get_db),
    ) -> SignInMethodsOut:
        user = await confirm_password(request, db, user, payload.current_password)
        if not payload.enabled:
            _, sso = ways_in(
                user, await identities_of(db, user.id), await enabled_provider(db),
                instance_password=True,
            )
            if not sso:
                await db.rollback()
                raise _coded_http_error(
                    409, LAST_SIGN_IN_METHOD,
                    "Link single sign-on first: without a password you would have no way in",
                )
        user.password_login_disabled = not payload.enabled
        await db.commit()
        await db.refresh(user)
        out = await methods_out(db, user)
        await db.rollback()
        return out

    async def require_admin(user: Any = Depends(auth.get_current_user)) -> Any:
        if not getattr(user, "is_admin", False):
            raise HTTPException(403, {"code": ADMIN_REQUIRED, "message": "Only an admin may do this"})
        return user

    async def admin_out(db: AsyncSession, admin: Any) -> AdminSsoOut:
        provider = await read_provider(db, Setting)
        instance_password = await policy.instance_enabled(db)
        lockout = await _lockout_reason(db, admin, provider)
        return AdminSsoOut(
            provider=AdminSsoProviderOut(**provider.as_json()) if provider else None,
            client_secret_set=bool(oidc.client_secret),
            redirect_uri=redirect_uri(provider.slug if provider else "authentik"),
            registration=await read_registration(db, Setting),
            password_login=instance_password,
            password_login_lockout=lockout,
        )

    async def _lockout_reason(
        db: AsyncSession, admin: Any, provider: ProviderSettings | None
    ) -> str | None:
        """Why instance password sign-in may not be off with ``provider``."""

        if provider is None or not provider.enabled:
            return "Enable single sign-on first"
        mine = await identities_of(db, admin.id)
        if not any(i.issuer == provider.issuer for i in mine):
            return f"Link your own account to {provider.label} first (Settings → Account)"
        return None

    @admin_router.get("/sso", response_model=AdminSsoOut)
    async def read_sso(
        admin: Any = Depends(require_admin), db: AsyncSession = Depends(auth.get_db)
    ) -> AdminSsoOut:
        out = await admin_out(db, admin)
        await db.rollback()
        return out

    @admin_router.patch("/sso", response_model=AdminSsoOut)
    async def update_sso(
        payload: _AdminSsoPatch,
        admin: Any = Depends(require_admin),
        db: AsyncSession = Depends(auth.get_db),
    ) -> AdminSsoOut:
        provider = await read_provider(db, Setting)
        if payload.provider is not None:
            provider = ProviderSettings(**payload.provider.model_dump())
            problem = provider_settings_problem(
                provider, allow_insecure_issuer=oidc.allow_insecure_issuer
            )
            if problem is not None:
                await db.rollback()
                raise _coded_http_error(422, SSO_SETTING_INVALID, problem)
        password_on = (
            payload.password_login
            if payload.password_login is not None
            else await policy.instance_enabled(db)
        )
        if not password_on:
            reason = await _lockout_reason(db, admin, provider)
            if reason is not None:
                await db.rollback()
                raise _coded_http_error(409, PASSWORD_LOGIN_LOCKOUT, reason)
        if payload.provider is not None and provider is not None:
            await write_provider(db, Setting, provider)
        if payload.registration is not None:
            await write_registration(db, Setting, payload.registration)
        if payload.password_login is not None:
            await write_password_login(db, Setting, payload.password_login)
        await db.commit()
        out = await admin_out(db, admin)
        await db.rollback()
        return out

    @admin_router.post("/sso/test", response_model=AdminSsoTestOut)
    async def test_sso(
        payload: _AdminSsoTestIn, _admin: Any = Depends(require_admin)
    ) -> AdminSsoTestOut:
        probe = ProviderSettings(slug="test", label="test", issuer=payload.issuer, client_id="test")
        problem = provider_settings_problem(probe, allow_insecure_issuer=oidc.allow_insecure_issuer)
        if problem is not None:
            return AdminSsoTestOut(ok=False, issuer=payload.issuer, error=problem)
        try:
            discovery = await client.discover(payload.issuer, fresh=True)
            keys = await client._keys(discovery, fresh=True)
        except OidcError as exc:
            return AdminSsoTestOut(ok=False, issuer=payload.issuer, error=exc.reason)
        if not keys.keys:
            return AdminSsoTestOut(ok=False, issuer=payload.issuer, error="the JWKS has no signing key")
        return AdminSsoTestOut(ok=True, issuer=payload.issuer, algorithms=list(discovery.algorithms))

    return auth_router, admin_router
