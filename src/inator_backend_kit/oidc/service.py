"""The single sign-on commands and queries over :class:`OidcUnitOfWork`.

:class:`OidcService` is what the routes call, one call per request. Each
command owns its transaction: it reads, decides, writes, builds its answer,
then commits; a refusal is an :class:`SsoError` and rolls back. A command
that checks the caller's password reads the hash in a unit of work it leaves
before bcrypt runs, so a burst of attempts does not hold database connections.

The lockout guard: nobody is left without a way in. A way in is a password
the account has, with password sign-in on for the instance, or a linked
identity at the enabled provider's issuer. Unlinking and removing one's
password are refused (409) when they would leave the caller none;
``PASSWORD_LOGIN=off`` takes effect only once an admin has an identity at the
enabled provider (``password_login``). ``PASSWORD_LOGIN_BREAK_GLASS`` is the
admins' emergency way back when the provider is down.

The redirect commands (:meth:`OidcService.start`, :meth:`OidcService.callback`)
answer a :class:`Redirect`: where the browser goes and which cookies change.
The routes turn it into the response; the service never sees one.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .._account_state import is_account_disabled, revoke_unused_invites
from ..auth import AuthConfig
from ..ids import entity_id_parser_for_model
from ..kit_settings import read_instance_settings
from ..password_login import NO_PASSWORD, PasswordLoginPolicy, has_password
from ..preferences import seed_detected_locale
from ..security import verify_password
from .config import OidcConfig, safe_next_path
from .contracts import (
    AdminSsoOut,
    AdminSsoTestOut,
    AuthorizeUrlOut,
    IdentityOut,
    SignInMethodsOut,
    SignInOptionsOut,
    SignInProviderOut,
)
from .errors import (
    CurrentPasswordInvalid,
    IdentityNotFound,
    LastSignInMethod,
    SsoAlreadyLinked,
    SsoNotConfigured,
    SsoProviderUnavailable,
)
from .._auth_session_values import SIGN_IN_SSO, SessionClient, SessionSignIn
from .pictures import PictureSync
from .ports import OidcProviderPort, SessionIssuer
from .provider import (
    ASYMMETRIC_KEY_TYPES,
    LEEWAY_SECONDS,
    LOGOUT_TOKEN_MAX_AGE_SECONDS,
    OidcError,
    VerifiedIdentity,
)
from .settings import DEFAULT_SLUG, ProviderSettings
from .sql import OidcUnitOfWork
from .state import ConsumedStates, SignInAttempt, states_match, unseal
from .usernames import username_candidates

logger = logging.getLogger(__name__)

# ``users.email`` (``AuthUserMixin``): String(255).
EMAIL_MAX_LENGTH = 255


@dataclass(frozen=True)
class Redirect:
    """A redirect route's answer.

    ``url`` is the provider's authorization URL (``start``); otherwise the
    browser goes to ``path`` + ``query`` on the application's origin.
    ``attempt`` is a new state cookie to set, ``clear_state`` drops the old
    one, ``session`` is a browser session to sign the browser into.
    """

    slug: str
    path: str = "/"
    query: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    attempt: SignInAttempt | None = None
    clear_state: bool = False
    session: tuple[str, datetime] | None = None


@dataclass(frozen=True)
class LinkStarted:
    answer: AuthorizeUrlOut
    attempt: SignInAttempt


@dataclass
class OidcFeature:
    """What every request's :class:`OidcService` shares (one per application)."""

    oidc: OidcConfig
    auth: AuthConfig
    policy: PasswordLoginPolicy
    provider: OidcProviderPort
    new_session: SessionIssuer
    state_key: bytes
    redirect_uri: Callable[[str], str]
    start_url: Callable[[str], str]
    consumed: ConsumedStates = field(default_factory=ConsumedStates)
    # The provider's picture as the account avatar (``pictures``); None: off.
    pictures: PictureSync | None = None
    # Back-channel logout tokens already acted on (their ``jti``), for as
    # long as one is accepted at all.
    consumed_logouts: ConsumedStates = field(
        default_factory=lambda: ConsumedStates(
            ttl=timedelta(seconds=LOGOUT_TOKEN_MAX_AGE_SECONDS + 2 * LEEWAY_SECONDS)
        )
    )

    def __post_init__(self) -> None:
        self.parse_user_id = entity_id_parser_for_model(self.auth.user_model, self.auth.id_parser)
        self.parse_identity_id = entity_id_parser_for_model(self.oidc.identity_model)

    def service(self, session: AsyncSession) -> OidcService:
        return OidcService(
            self,
            lambda: OidcUnitOfWork(session, self.auth.user_model, self.oidc.identity_model),
            session=session,
        )


class OidcService:
    def __init__(
        self,
        feature: OidcFeature,
        unit_of_work: Callable[[], OidcUnitOfWork],
        *,
        session: AsyncSession | None = None,
    ) -> None:
        self._f = feature
        self._session = session
        self._cfg = feature.oidc
        self._policy = feature.policy
        self._unit_of_work = unit_of_work

    # Helpers

    def _provider_out(self, provider: ProviderSettings) -> SignInProviderOut:
        return SignInProviderOut(
            slug=provider.slug, label=provider.label, start_url=self._f.start_url(provider.slug)
        )

    @staticmethod
    def _ways_in(
        user: Any, identities: list[Any], provider: ProviderSettings | None, *, instance_password: bool
    ) -> tuple[bool, bool]:
        password = has_password(user) and instance_password
        sso = provider is not None and any(i.issuer == provider.issuer for i in identities)
        return password, sso

    async def _methods_out(self, uow: OidcUnitOfWork, user: Any) -> SignInMethodsOut:
        provider = self._cfg.enabled_provider()
        instance_password = await self._policy.instance_enabled(uow.session)
        identities = await uow.accounts.identities_of(user.id)
        out: list[IdentityOut] = []
        for identity in identities:
            rest = [i for i in identities if i.id != identity.id]
            password, sso = self._ways_in(user, rest, provider, instance_password=instance_password)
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
        _, sso = self._ways_in(user, identities, provider, instance_password=instance_password)
        linked_issuers = {i.issuer for i in identities}
        return SignInMethodsOut(
            has_password=has_password(user),
            password_login_instance=instance_password,
            can_remove_password=has_password(user) and sso,
            identities=out,
            linkable=(
                [self._provider_out(provider)]
                if provider is not None and provider.issuer not in linked_issuers
                else []
            ),
        )

    async def _verify_password(self, user_id: Any, password: str) -> None:
        """CurrentPasswordInvalid unless ``password`` is the account's."""

        async with self._unit_of_work() as uow:
            user = await uow.accounts.user(user_id)
            stored = (user.password_hash or NO_PASSWORD) if user is not None else NO_PASSWORD
        # The unit of work is left: no connection is held while bcrypt runs.
        valid = bool(stored) and await self._f.auth.password_work_limiter.run(
            verify_password, password, stored
        )
        if not valid:
            raise CurrentPasswordInvalid()

    async def _user(self, uow: OidcUnitOfWork, user_id: Any, *, for_update: bool = False) -> Any:
        user = await uow.accounts.user(user_id, for_update=for_update)
        if user is None:
            raise IdentityNotFound()
        return user

    # Queries

    async def sign_in_options(self) -> SignInOptionsOut:
        provider = self._cfg.enabled_provider()
        async with self._unit_of_work() as uow:
            instance_password = await self._policy.instance_enabled(uow.session)
        return SignInOptionsOut(
            password_login=instance_password or self._policy.break_glass,
            providers=[self._provider_out(provider)] if provider is not None else [],
        )

    async def sign_in_methods(self, user_id: Any) -> SignInMethodsOut:
        async with self._unit_of_work() as uow:
            return await self._methods_out(uow, await self._user(uow, user_id))

    async def admin_status(self) -> AdminSsoOut:
        provider = self._cfg.provider
        enabled = self._cfg.enabled_provider()
        async with self._unit_of_work() as uow:
            lockout = (
                None if self._policy.switched_on else await self._policy.lockout_reason(uow.session)
            )
            without = await uow.accounts.accounts_without_identity_at(
                enabled.issuer if enabled is not None else None
            )
        return AdminSsoOut(
            configured=provider is not None,
            enabled=enabled is not None,
            label=provider.label if provider else None,
            issuer=provider.issuer if provider else None,
            client_id=provider.client_id if provider else None,
            client_secret_set=bool(self._cfg.client_secret),
            redirect_uri=self._f.redirect_uri(provider.slug if provider else DEFAULT_SLUG),
            registration=self._cfg.registration,
            password_login=self._policy.switched_on,
            password_login_effective=self._policy.switched_on or lockout is not None,
            password_login_lockout=lockout,
            accounts_without_sso=without,
            break_glass=self._policy.break_glass,
        )

    async def admin_test(self) -> AdminSsoTestOut:
        """Discovery, JWKS and asymmetric signing of the configured provider."""

        provider = self._cfg.provider
        if provider is None:
            return AdminSsoTestOut(
                ok=False, issuer="", error="OIDC_ISSUER and OIDC_CLIENT_ID are not set"
            )
        issuer = provider.issuer
        try:
            discovery = await self._f.provider.discover(issuer, fresh=True)
            keys = await self._f.provider.keys(discovery, fresh=True)
        except OidcError as exc:
            return AdminSsoTestOut(ok=False, issuer=issuer, error=exc.reason)
        if not any(key.key_type in ASYMMETRIC_KEY_TYPES for key in keys.keys):
            return AdminSsoTestOut(
                ok=False,
                issuer=issuer,
                error=(
                    "the JWKS has no public signing key "
                    "(in Authentik: pick a signing key in the provider)"
                ),
            )
        return AdminSsoTestOut(ok=True, issuer=issuer, algorithms=list(discovery.algorithms))

    # Commands

    async def start_link(self, user_id: Any, slug: str, password: str) -> LinkStarted:
        """With the caller's password, an authorization URL whose callback links."""

        await self._verify_password(user_id, password)
        provider = self._cfg.enabled_provider(slug)
        if provider is None:
            raise SsoNotConfigured()
        async with self._unit_of_work() as uow:
            # Read before the unit of work ends: its rollback expires the rows.
            issuers = {i.issuer for i in await uow.accounts.identities_of(user_id)}
        if provider.issuer in issuers:
            raise SsoAlreadyLinked(provider.label)
        try:
            discovery = await self._f.provider.discover(provider.issuer)
        except OidcError as exc:
            logger.warning("SSO link (%s): %s", provider.issuer, exc.reason)
            raise SsoProviderUnavailable(provider.label) from exc
        attempt = SignInAttempt.new(
            slug=slug, intent="link", user_id=str(user_id), next_path=self._cfg.account_path
        )
        url = self._f.provider.authorization_url(
            discovery, provider, redirect_uri=self._f.redirect_uri(slug),
            state=attempt.state, nonce=attempt.nonce, code_verifier=attempt.code_verifier,
        )
        return LinkStarted(answer=AuthorizeUrlOut(authorize_url=url), attempt=attempt)

    async def unlink(self, user_id: Any, identity_id: str, password: str) -> SignInMethodsOut:
        await self._verify_password(user_id, password)
        try:
            parsed = self._f.parse_identity_id(identity_id)
        except Exception:
            raise IdentityNotFound() from None
        async with self._unit_of_work() as uow:
            # Locked first: an unlink and a password removal at once would
            # each count the other's method and leave the account no way in.
            user = await self._user(uow, user_id, for_update=True)
            identities = await uow.accounts.identities_of(user.id)
            target = next((i for i in identities if i.id == parsed), None)
            if target is None:
                raise IdentityNotFound()
            password_ok, sso = self._ways_in(
                user, [i for i in identities if i.id != target.id], self._cfg.enabled_provider(),
                instance_password=await self._policy.instance_enabled(uow.session),
            )
            if not (password_ok or sso):
                raise LastSignInMethod("This is your only way to sign in")
            await uow.accounts.delete_identity(target)
            answer = await self._methods_out(uow, user)
            await uow.commit()
            return answer

    async def remove_password(self, user_id: Any, password: str) -> SignInMethodsOut:
        """The account goes without a password; an admin's reset code gives one back."""

        await self._verify_password(user_id, password)
        async with self._unit_of_work() as uow:
            # Locked first, as in unlink: the identity counted here stays.
            user = await self._user(uow, user_id, for_update=True)
            _, sso = self._ways_in(
                user, await uow.accounts.identities_of(user.id), self._cfg.enabled_provider(),
                instance_password=True,
            )
            if not sso:
                raise LastSignInMethod(
                    "Link single sign-on first: without a password you would have no way in"
                )
            user.password_hash = NO_PASSWORD
            await uow.accounts.reload(user)
            answer = await self._methods_out(uow, user)
            await uow.commit()
            return answer

    async def start(self, slug: str, next_path: str | None) -> Redirect:
        provider = self._cfg.enabled_provider(slug)
        if provider is None:
            return Redirect(slug, self._cfg.login_path, {"sso_error": "not_configured"})
        try:
            discovery = await self._f.provider.discover(provider.issuer)
        except OidcError as exc:
            logger.warning("SSO start (%s): %s", provider.issuer, exc.reason)
            return Redirect(slug, self._cfg.login_path, {"sso_error": exc.code})
        attempt = SignInAttempt.new(slug=slug, next_path=safe_next_path(next_path))
        url = self._f.provider.authorization_url(
            discovery, provider, redirect_uri=self._f.redirect_uri(slug),
            state=attempt.state, nonce=attempt.nonce, code_verifier=attempt.code_verifier,
        )
        return Redirect(slug, url=url, attempt=attempt)

    async def callback(
        self,
        slug: str,
        *,
        sealed_attempt: str | None,
        state: str | None,
        code: str | None,
        error: str | None,
        rate_limited: bool,
        client: SessionClient | None = None,
        locale: str | None = None,
    ) -> Redirect:
        """Back from the provider: sign in, link or register, and say where to go.

        ``client`` is the browser that came back, recorded on the session it
        starts (``BrowserSessionClientMixin``). ``locale`` is its language
        (``Accept-Language``): an account registered here starts with it as
        its browser locale.
        """

        attempt = unseal(sealed_attempt, self._f.state_key)
        linking = attempt is not None and attempt.intent == "link"

        def fail(reason: str) -> Redirect:
            if linking:
                return Redirect(slug, self._cfg.account_path, {"sso_link": reason}, clear_state=True)
            return Redirect(slug, self._cfg.login_path, {"sso_error": reason}, clear_state=True)

        if (
            attempt is None
            or attempt.slug != slug
            or not states_match(attempt.state, state)
            or not self._f.consumed.consume(attempt.state)
        ):
            return fail("state_invalid")
        if error is not None:
            return fail("cancelled" if error == "access_denied" else "provider_error")
        if not code:
            return fail("provider_error")
        if rate_limited:
            return fail("rate_limited")
        provider = self._cfg.enabled_provider(slug)
        if provider is None:
            return fail("not_configured")
        port = self._f.provider
        try:
            discovery = await port.discover(provider.issuer)
            id_token = await port.exchange_code(
                discovery, provider, client_secret=self._cfg.client_secret, code=code,
                redirect_uri=self._f.redirect_uri(slug), code_verifier=attempt.code_verifier,
            )
            verified = await port.verify_id_token(
                discovery, provider, id_token, nonce=attempt.nonce,
                groups_claim=self._cfg.groups_claim,
            )
        except OidcError as exc:
            logger.warning("SSO callback (%s): %s", provider.issuer, exc.reason)
            return fail(exc.code)
        if linking:
            return await self._link(slug, attempt, provider, verified, fail)
        return await self._sign_in(slug, attempt, provider, verified, fail, client, locale)

    async def backchannel_logout(self, slug: str, logout_token: str) -> int:
        """End the sessions a provider's back-channel logout token names
        (OpenID Connect Back-Channel Logout 1.0); how many ended.

        ``OidcError`` when the token is refused (``token_invalid``) or the
        provider's keys cannot be had (``provider_error``). A token naming
        nobody known here ends nothing and is no error.
        """

        provider = self._cfg.enabled_provider(slug)
        if provider is None:
            raise OidcError("not_configured", "single sign-on is not enabled")
        port = self._f.provider
        discovery = await port.discover(provider.issuer)
        claims = await port.verify_logout_token(discovery, provider, logout_token)
        token_id = f"{claims.issuer} {claims.jti}"
        if not self._f.consumed_logouts.consume(token_id):
            raise OidcError("token_invalid", "the logout token was used before")
        session_model = self._f.auth.browser_session.session_model
        try:
            async with self._unit_of_work() as uow:
                user_id = None
                if claims.subject is not None:
                    identity = await uow.accounts.identity_by_subject(
                        claims.issuer, claims.subject
                    )
                    if identity is None:
                        return 0
                    user_id = identity.user_id
                ended = await uow.accounts.end_browser_sessions(
                    session_model, user_id=user_id, sid=claims.sid
                )
                await uow.commit()
        except BaseException:
            # Nothing was ended: the provider's retry of the same token must
            # be acted on. Ending sessions again is harmless, so a duplicate
            # in flight meanwhile is too.
            self._f.consumed_logouts.release(token_id)
            raise
        logger.info(
            "SSO back-channel logout (%s): %d session(s) ended", provider.issuer, ended
        )
        return ended

    async def _link(
        self,
        slug: str,
        attempt: SignInAttempt,
        provider: ProviderSettings,
        verified: VerifiedIdentity,
        fail: Callable[[str], Redirect],
    ) -> Redirect:
        try:
            owner_id = self._f.parse_user_id(attempt.user_id)
        except Exception:
            return fail("state_invalid")
        async with self._unit_of_work() as uow:
            owner = await uow.accounts.user(owner_id)
            if owner is None or is_account_disabled(owner):
                return fail("account_disabled")
            linked = await uow.accounts.identity_by_subject(verified.issuer, verified.subject)
            if linked is not None:
                return fail("linked" if linked.user_id == owner.id else "identity_in_use")
            if any(i.issuer == verified.issuer for i in await uow.accounts.identities_of(owner.id)):
                return fail("already_linked")
            if (refused := self._refusal(verified)) is not None:
                return fail(refused)
            owner_id = owner.id
            try:
                await uow.accounts.add_identity(
                    user_id=owner_id, provider=provider.slug, issuer=verified.issuer,
                    subject=verified.subject, email=verified.email,
                )
                await uow.commit()
            except IntegrityError:
                return fail("identity_in_use")
        await self._sync_picture(owner_id, verified)
        return Redirect(slug, self._cfg.account_path, {"sso_link": "linked"}, clear_state=True)

    async def _sign_in(
        self,
        slug: str,
        attempt: SignInAttempt,
        provider: ProviderSettings,
        verified: VerifiedIdentity,
        fail: Callable[[str], Redirect],
        client: SessionClient | None = None,
        locale: str | None = None,
    ) -> Redirect:
        now = datetime.fromtimestamp(self._cfg.clock(), timezone.utc)
        async with self._unit_of_work() as uow:
            linked = await uow.accounts.identity_by_subject(verified.issuer, verified.subject)
            if linked is not None:
                user = await uow.accounts.user(linked.user_id)
                if user is None or is_account_disabled(user):
                    return fail("account_disabled")
                if (refused := self._refusal(verified)) is not None:
                    # Removed from every group, the account is refused; the
                    # admin role the groups no longer give goes all the same.
                    if await self._admin_from_groups(uow, user, verified, grant=False):
                        await uow.commit()
                    return fail(refused)
                await self._admin_from_groups(uow, user, verified)
                linked.last_login_at = now
                if verified.email is not None:
                    linked.email = verified.email
            else:
                if (refused := self._refusal(verified)) is not None:
                    return fail(refused)
                if not self._cfg.registration:
                    return fail("not_linked")
                try:
                    user = await self._register(uow, verified, locale)
                    if user is None:
                        return fail("registration_unavailable")
                    await uow.accounts.add_identity(
                        user_id=user.id, provider=provider.slug, issuer=verified.issuer,
                        subject=verified.subject, email=verified.email, last_login_at=now,
                    )
                    await self._admin_from_groups(uow, user, verified)
                except IntegrityError:
                    # A concurrent first sign-in of the same identity, or a name taken meanwhile.
                    return fail("registration_unavailable")
            session = await self._f.new_session(
                user.id,
                uow.session,
                client=client,
                sign_in=SessionSignIn(SIGN_IN_SSO, provider.label, oidc_sid=verified.sid),
            )
            user_id = user.id
            await uow.commit()
        await self._sync_email(user_id, verified)
        await self._sync_picture(user_id, verified)
        return Redirect(slug, attempt.next_path, clear_state=True, session=session)

    def _refusal(self, verified: VerifiedIdentity) -> str | None:
        """Why ``OIDC_ALLOWED_GROUPS`` refuses the identity, or None.

        Unset: nobody is refused. Set: the identity must be in one of them
        (``OIDC_ADMIN_GROUPS`` does not widen it); a token without the
        groups claim is refused as ``groups_missing``, since a missing claim
        is a provider misconfiguration, not proof of membership.
        """

        allowed = self._cfg.allowed_groups
        if allowed is None:
            return None
        if verified.groups is None:
            logger.warning(
                "SSO refused: OIDC_ALLOWED_GROUPS is set but the ID token from %s has no %r "
                "claim; check the provider's scope mapping",
                verified.issuer, self._cfg.groups_claim,
            )
            return "groups_missing"
        if verified.groups & allowed:
            return None
        logger.warning(
            "SSO refused: subject %s of %s is in none of OIDC_ALLOWED_GROUPS (groups seen: %s)",
            verified.subject, verified.issuer, _names(verified.groups),
        )
        return "not_allowed"

    async def _admin_from_groups(
        self, uow: OidcUnitOfWork, user: Any, verified: VerifiedIdentity, *, grant: bool = True
    ) -> bool:
        """``OIDC_ADMIN_GROUPS`` at a single sign-on, in its transaction;
        whether the role changed.

        The admin role mirrors the groups exactly: a member is an admin, a
        non-member is not, whoever made the role and however many admins
        remain. A token without the groups claim changes nothing (a missing
        claim is a mapping problem, not "not a member"). Each change and
        each missing claim is logged as a warning. Password sign-ins never
        come here, so an account that never uses single sign-on keeps its
        role. ``grant=False`` (a sign-in ``OIDC_ALLOWED_GROUPS`` refuses)
        only takes the role: a refused account is never made an admin.
        """

        groups = self._cfg.admin_groups
        if groups is None:
            return False
        who = _who(user)
        if verified.groups is None:
            logger.warning(
                "SSO sign-in: OIDC_ADMIN_GROUPS is set but the ID token for %s has no %r claim; "
                "the admin role is left as it is (check the provider's scope mapping)",
                who, self._cfg.groups_claim,
            )
            return False
        member = bool(verified.groups & groups)
        if bool(user.is_admin) == member or (member and not grant):
            return False
        user.is_admin = member
        if not member:
            # As when an admin takes the role: an invite made as an admin is
            # not one a member may make.
            settings = await read_instance_settings(uow.session, self._f.auth.setting_model)
            if settings.invite_creators == "admins":
                await revoke_unused_invites(uow.session, self._f.auth.invite_model, user.id)
        logger.warning(
            "SSO sign-in: %s %s admin by OIDC_ADMIN_GROUPS (groups seen: %s)",
            who, "is now an" if member else "is no longer an", _names(verified.groups),
        )
        return True

    async def _sync_email(self, user_id: Any, verified: VerifiedIdentity) -> None:
        """The provider's verified email as the account's (``sync_email``),
        after the sign-in committed: nothing in it can fail the sign-in.

        Kept as it is when the provider does not vouch for the address, when
        it is the same in any letter case, or when another account has it
        (logged: two accounts never share an address)."""

        email = verified.email
        if not (self._cfg.sync_email and verified.email_verified and email):
            return
        if len(email) > EMAIL_MAX_LENGTH:
            logger.warning("SSO sign-in: the provider's email is too long to store; kept the account's")
            return
        try:
            async with self._unit_of_work() as uow:
                user = await uow.accounts.user(user_id, for_update=True)
                if user is None or not hasattr(user, "email"):
                    return
                if (user.email or "").lower() == email.lower():
                    return
                if await uow.accounts.email_taken(email):
                    logger.warning(
                        "SSO sign-in: the provider's email of account %s is another "
                        "account's; the account keeps its own",
                        user.id,
                    )
                    return
                user.email = email
                await uow.commit()
        except IntegrityError:
            # Another account took the address meanwhile.
            logger.warning(
                "SSO sign-in: the provider's email of account %s was taken meanwhile; "
                "the account keeps its own",
                user_id,
            )
        except Exception as exc:  # an email never fails a sign-in
            logger.warning(
                "SSO sign-in: the provider's email of account %s was not stored (%s); "
                "the account keeps its own",
                user_id,
                type(exc).__name__,
            )

    async def _sync_picture(self, user_id: Any, verified: VerifiedIdentity) -> None:
        """The provider's picture as the avatar, after the sign-in committed:
        its fetch holds no transaction, and nothing in it can fail the sign-in."""

        if self._f.pictures is None or verified.picture is None or self._session is None:
            return
        await self._f.pictures.after_sign_in(
            self._session, user_id=user_id, issuer=verified.issuer,
            subject=verified.subject, picture=verified.picture,
        )

    async def _register(
        self, uow: OidcUnitOfWork, identity: VerifiedIdentity, locale: str | None = None
    ) -> Any | None:
        """A new account for ``identity`` (not committed); None when none can be
        made. ``locale`` becomes its browser locale (``detected_locale``) where
        the application keeps preferences."""

        if not await uow.accounts.any_user():
            # The first account still registers with BOOTSTRAP_CODE.
            return None
        email = None
        if identity.email_verified and identity.email:
            # Never joined to an account that has it: the new one goes without.
            email = None if await uow.accounts.email_taken(identity.email) else identity.email
        candidates = username_candidates(identity.preferred_username, identity.email)
        taken = await uow.accounts.taken_usernames(candidates)
        username = next((c for c in candidates if c not in taken), None)
        if username is None:
            return None
        fields: dict[str, Any] = {"username": username, "password_hash": NO_PASSWORD}
        if email is not None:
            fields["email"] = email
        user = await uow.accounts.add_user(**fields)
        if self._f.auth.after_register_fn is not None:
            await self._f.auth.after_register_fn(user, uow.session)
        preferences_model = self._f.auth.account_preferences_model
        if preferences_model is not None and locale is not None:
            await seed_detected_locale(uow.session, preferences_model, user.id, locale)
        return user


def _names(groups: frozenset[str]) -> str:
    return ", ".join(sorted(groups)) or "none"


def _who(user: Any) -> str:
    name = getattr(user, "username", None)
    return f"account {user.id} ({name})" if name else f"account {user.id}"
