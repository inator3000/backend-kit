"""Stateful browser-session runtime used by :mod:`inator_backend_kit.auth`.

The public auth module owns FastAPI route composition and keeps the historical
endpoint closures stable.  This private engine owns refresh-family persistence,
cookie handling and token rotation so those security-sensitive operations can
be reviewed and tested as one bounded unit.
"""

from __future__ import annotations

import hmac
import logging
import secrets
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from math import ceil
from threading import Lock
from time import monotonic
from typing import Any, Literal

from fastapi import HTTPException, Request, Response
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ._account_rules import _coded_http_error
from ._account_state import delete_user_push_subscriptions, is_account_disabled
from ._auth_browser import BrowserSessionConfig, _normalize_browser_origin
from .audit import INCLUDE_ALL_WORKSPACES_OPTION
from .api_models import AuthAccessTokenOut
from ._auth_session_values import (
    AUTH_PROVIDER_MAX_LENGTH,
    SIGN_IN_METHODS,
    SIGN_IN_SSO,
    SessionClient,
    SessionSignIn,
)
from .ids import EntityId, EntityIdParser, InvalidEntityId
from .user_agents import USER_AGENT_MAX_LENGTH, parse_user_agent
from .security import (
    SecurityConfig,
    decode_token,
    make_access_token,
    make_refresh_token,
    make_session_family_hint,
)


# Longest client address kept: an IPv6 address with a zone fits.
_IP_ADDRESS_MAX_LENGTH = 64

LOGGER = logging.getLogger(__name__)

# ``detail.code`` of the 403 a browser request from a foreign origin gets;
# ``inator_backend_kit.auth`` re-exports it.
ORIGIN_NOT_ALLOWED = "origin_not_allowed"
ORIGIN_NOT_ALLOWED_MESSAGE = "Origin not allowed"
# An Origin header that does not parse is logged cut to this many characters.
_LOGGED_ORIGIN_MAX_LENGTH = 200


class _RefusedOriginLog:
    """One WARNING per distinct refused origin, so an admin sees the cause.

    A refused origin is logged again after ``interval`` seconds at the
    earliest, at most ``max_keys`` origins are remembered (the oldest is
    forgotten first), and no more than ``burst`` lines are written per
    ``interval`` in total, so a client sending a new Origin on every request
    cannot flood the log.
    """

    def __init__(
        self,
        *,
        interval: float = 3600.0,
        max_keys: int = 256,
        burst: int = 20,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._interval = interval
        self._max_keys = max_keys
        self._burst = burst
        self._clock = clock
        self._seen: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._window_start = float("-inf")
        self._window_count = 0
        self._lock = Lock()

    def _admit(self, key: tuple[str, str]) -> bool:
        now = self._clock()
        with self._lock:
            last = self._seen.get(key)
            if last is not None and now - last < self._interval:
                return False
            if now - self._window_start >= self._interval:
                self._window_start = now
                self._window_count = 0
            if self._window_count >= self._burst:
                return False
            self._window_count += 1
            self._seen[key] = now
            self._seen.move_to_end(key)
            while len(self._seen) > self._max_keys:
                self._seen.popitem(last=False)
            return True

    def refused(
        self,
        origin: str,
        expected_origin: str,
        source: Literal["configured", "request"],
    ) -> None:
        if not self._admit((origin, expected_origin)):
            return
        if source == "configured":
            LOGGER.warning(
                "refused browser origin %r; the app's address is %r "
                "(BROWSER_SESSION_PUBLIC_ORIGIN; list other addresses in "
                "BROWSER_SESSION_ALLOWED_ORIGINS)",
                origin,
                expected_origin,
            )
        else:
            LOGGER.warning(
                "refused browser origin %r; the app's address, as derived from "
                "the request, is %r (set BROWSER_SESSION_PUBLIC_ORIGIN, or have "
                "the reverse proxy pass the original host and scheme: "
                "FORWARDED_ALLOW_IPS)",
                origin,
                expected_origin,
            )


def session_client(request: Request) -> SessionClient:
    """The request's User-Agent and ASGI-resolved peer address.

    The address is ``request.client``: behind a proxy, the ASGI server's
    trusted-proxy setting (uvicorn's ``FORWARDED_ALLOW_IPS``) makes it the
    real client's, as for the rate limiters.
    """

    user_agent = request.headers.get("user-agent") or None
    peer = request.client.host if request.client is not None else None
    return SessionClient(
        user_agent=user_agent[:USER_AGENT_MAX_LENGTH] if user_agent else None,
        ip_address=peer[:_IP_ADDRESS_MAX_LENGTH] if peer else None,
    )


@dataclass(frozen=True)
class _BrowserAuthRuntime:
    """Bound browser refresh-family operations for one auth router."""

    config: BrowserSessionConfig
    security: SecurityConfig
    session_model: type
    user_model: type
    parse_user_id: EntityIdParser
    parse_session_id: EntityIdParser
    get_db: Callable[..., Any]
    cleanup_sessions: Callable[..., Awaitable[int]]
    refresh_token_max_length: int
    # API tokens deleted together with the sessions, when the app opts in.
    token_model: type | None = None
    revoke_tokens_on_password_change: bool = False
    revoke_tokens_on_revoke_all: bool = False
    # Web Push subscriptions forgotten when every session ends.
    push_subscription_model: type | None = None
    refused_origins: _RefusedOriginLog = field(
        default_factory=_RefusedOriginLog, compare=False, repr=False
    )

    @property
    def records_client(self) -> bool:
        """Whether the session table has ``BrowserSessionClientMixin``'s columns."""

        return hasattr(self.session_model, "user_agent") and hasattr(
            self.session_model, "ip_address"
        )

    def _client_values(self, client: SessionClient | None) -> dict[str, Any]:
        if client is None or not self.records_client:
            return {}
        return {"user_agent": client.user_agent, "ip_address": client.ip_address}

    @property
    def records_sign_in(self) -> bool:
        """Whether the session table has ``BrowserSessionSignInMixin``'s columns."""

        return hasattr(self.session_model, "auth_method") and hasattr(
            self.session_model, "auth_provider"
        )

    def _sign_in_values(self, sign_in: SessionSignIn | None) -> dict[str, Any]:
        if sign_in is None:
            return {}
        values: dict[str, Any] = {}
        if sign_in.oidc_sid is not None and hasattr(self.session_model, "oidc_sid"):
            values["oidc_sid"] = sign_in.oidc_sid
        if not self.records_sign_in:
            return values
        # OIDC_BUTTON_LABEL is refused beyond the column's length at start-up,
        # but a ProviderSettings built in code is not: cut its name to fit
        # rather than fail every single sign-on on the column.
        provider = sign_in.provider[:AUTH_PROVIDER_MAX_LENGTH] if sign_in.provider else None
        return {**values, "auth_method": sign_in.method, "auth_provider": provider}

    async def _revoke_api_tokens(self, user_id: EntityId, db: AsyncSession) -> None:
        """Delete every API token of the user, in the caller's transaction.

        The account's tokens in every workspace: the workspace statement scope
        is lifted for this one statement.
        """

        tokens = self.token_model
        if tokens is None:
            raise RuntimeError("API-token revocation needs the token model")
        await db.execute(
            delete(tokens)
            .where(tokens.user_id == user_id)
            .execution_options(
                synchronize_session=False,
                **{INCLUDE_ALL_WORKSPACES_OPTION: True},
            )
        )

    async def cleanup_batch(self) -> None:
        dependency = self.get_db()
        close_dependency = getattr(dependency, "aclose", None)
        try:
            async for cleanup_db in dependency:
                try:
                    await self.cleanup_sessions(
                        self.session_model,
                        cleanup_db,
                        retention=self.config.cleanup_retention,
                        batch_size=self.config.cleanup_batch_size,
                    )
                    await cleanup_db.commit()
                except BaseException:
                    await cleanup_db.rollback()
                    raise
                break
        finally:
            if close_dependency is not None:
                await close_dependency()

    def validate_request(self, request: Request) -> None:
        origin = request.headers.get("origin")
        if not origin:
            raise HTTPException(403, "Origin header required")
        normalized: str | None
        try:
            normalized = _normalize_browser_origin(origin)
        except TypeError, ValueError:
            normalized = None
        source: Literal["configured", "request"]
        if self.config.public_origin is not None:
            expected_origin = self.config.public_origin
            source = "configured"
        else:
            request_origin = f"{request.url.scheme}://{request.url.netloc}"
            expected_origin = _normalize_browser_origin(request_origin)
            source = "request"
        allowed = {expected_origin, *self.config.allowed_origins}
        if normalized is not None and normalized in allowed:
            return
        # The two origins only: the browser's, which it sent, and the app's
        # own address, which is public or is what the server sees itself as
        # (the clue a self-hoster behind a reverse proxy needs).
        # Logged with repr(): the Origin, and a derived address, are headers.
        logged = (
            normalized if normalized is not None else origin[:_LOGGED_ORIGIN_MAX_LENGTH]
        )
        self.refused_origins.refused(logged, expected_origin, source)
        raise _coded_http_error(
            403,
            ORIGIN_NOT_ALLOWED,
            ORIGIN_NOT_ALLOWED_MESSAGE,
            params={
                "origin": normalized,
                "expected_origin": expected_origin,
                "source": source,
            },
        )

    @staticmethod
    def _as_utc(value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            # SQLite drops timezone information even for timezone-aware
            # DateTime columns. Values written by the kit are always UTC.
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _new_family_expiry(self) -> datetime:
        expiry = datetime.now(timezone.utc) + self.security.refresh_ttl
        # JWT NumericDate has second precision. Persist that same instant so
        # the database family, signed token and browser cookie cannot drift.
        return datetime.fromtimestamp(int(expiry.timestamp()), timezone.utc)

    def _set_refresh_cookie(
        self,
        response: Response,
        token: str,
        expires_at: datetime,
    ) -> str:
        """Set the refresh and family-hint cookies; return the session ID."""
        absolute_expiry = self._as_utc(expires_at)
        remaining_seconds = max(
            0,
            ceil((absolute_expiry - datetime.now(timezone.utc)).total_seconds()),
        )
        response.set_cookie(
            key=self.config.cookie_name,
            value=token,
            max_age=remaining_seconds,
            expires=absolute_expiry,
            path=self.config.cookie_path,
            secure=self.config.secure,
            httponly=True,
            samesite=self.config.same_site,
        )
        # Rotation can commit in the last fraction of the family lifetime.
        # The just-issued token may cross its NumericDate boundary before the
        # response cookie is assembled; signature/type claims remain safe to
        # use for the revocation-only companion hint.
        decoded = decode_token(self.security, token, verify_exp=False)
        if (
            not decoded
            or decoded.get("type") != "refresh"
            or not isinstance(decoded.get("sub"), str)
            or not isinstance(decoded.get("sid"), str)
        ):
            raise RuntimeError(
                "Cannot issue a family hint for an invalid refresh token"
            )
        family_expires_at = absolute_expiry + self.config.family_cookie_grace
        family_hint = make_session_family_hint(
            self.security,
            decoded["sub"],
            decoded["sid"],
            expires_at=family_expires_at,
        )
        response.set_cookie(
            key=self.config.family_cookie_name,
            value=family_hint,
            max_age=max(
                0,
                ceil((family_expires_at - datetime.now(timezone.utc)).total_seconds()),
            ),
            expires=family_expires_at,
            path=self.config.cookie_path,
            secure=self.config.secure,
            httponly=True,
            samesite=self.config.same_site,
        )
        return decoded["sid"]

    def clear_refresh_cookie(
        self,
        response: Response,
        *,
        clear_family: bool = False,
    ) -> None:
        response.delete_cookie(
            key=self.config.cookie_name,
            path=self.config.cookie_path,
            secure=self.config.secure,
            httponly=True,
            samesite=self.config.same_site,
        )
        if clear_family:
            response.delete_cookie(
                key=self.config.family_cookie_name,
                path=self.config.cookie_path,
                secure=self.config.secure,
                httponly=True,
                samesite=self.config.same_site,
            )

    @staticmethod
    def set_private_response_headers(response: Response) -> None:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"

    def refresh_rejection(self, detail: Any) -> HTTPException:
        response = Response()
        self.set_private_response_headers(response)
        self.clear_refresh_cookie(response)
        headers = {
            "Cache-Control": response.headers["cache-control"],
            "Pragma": response.headers["pragma"],
        }
        cookie_header = response.headers.get("set-cookie")
        if cookie_header is not None:
            headers["Set-Cookie"] = cookie_header
        return HTTPException(401, detail, headers=headers)

    def issue_auth_response(
        self,
        user_id: EntityId,
        refresh_token: str,
        refresh_expires_at: datetime,
        response: Response | None,
    ) -> AuthAccessTokenOut:
        if response is None:
            raise RuntimeError("FastAPI did not provide a response object")
        self.set_private_response_headers(response)
        session_id = self._set_refresh_cookie(
            response,
            refresh_token,
            refresh_expires_at,
        )
        # The access token belongs to the refresh family set in the cookie, so
        # revoking or expiring that family also ends the access token.
        access_token = make_access_token(
            self.security,
            user_id,
            session_id=session_id,
        )
        return AuthAccessTokenOut(access_token=access_token)

    @staticmethod
    def _jti_hash(token_id: str) -> str:
        return sha256(token_id.encode("utf-8")).hexdigest()

    def _next_token_id(self, token_id: str, session_id: EntityId) -> str:
        """The ID of the refresh token that replaces ``token_id``.

        With a grace period it follows from the old one (keyed by the JWT
        secret, so only the server can tell it). That makes the session row's
        current ID enough to recognise the token it has just replaced, and
        every request racing with that token gets the same successor.
        """

        if self.config.refresh_reuse_grace <= timedelta(0):
            return secrets.token_urlsafe(32)
        return hmac.new(
            self.security.secret.encode("utf-8"),
            f"refresh-successor\0{session_id}\0{token_id}".encode("utf-8"),
            sha256,
        ).hexdigest()

    async def _just_replaced(
        self,
        session_id: EntityId,
        user_id: EntityId,
        next_token_id: str,
        now: datetime,
        db: AsyncSession,
    ) -> Any:
        """The live session whose current token replaced the presented one
        within the grace period, or None.

        Reads only: ``updated_at`` stays the refresh's own time, so replays
        cannot stretch the period.
        """

        grace = self.config.refresh_reuse_grace
        if grace <= timedelta(0):
            return None
        S = self.session_model
        return (
            await db.execute(
                select(S.user_id, S.expires_at).where(
                    S.id == session_id,
                    S.user_id == user_id,
                    S.current_jti_hash == self._jti_hash(next_token_id),
                    S.revoked_at.is_(None),
                    S.expires_at > now,
                    S.updated_at >= now - grace,
                )
            )
        ).one_or_none()

    async def new_session(
        self,
        user_id: EntityId,
        db: AsyncSession,
        *,
        client: SessionClient | None = None,
        sign_in: SessionSignIn | None = None,
    ) -> tuple[str, datetime]:
        family_expires_at = self._new_family_expiry()
        token_id = secrets.token_urlsafe(32)
        session = self.session_model(
            user_id=user_id,
            current_jti_hash=self._jti_hash(token_id),
            expires_at=family_expires_at,
            revoked_at=None,
            **self._client_values(client),
            **self._sign_in_values(sign_in),
        )
        db.add(session)
        await db.flush()
        return (
            make_refresh_token(
                self.security,
                user_id,
                token_id=token_id,
                session_id=session.id,
                expires_at=family_expires_at,
            ),
            family_expires_at,
        )

    def _decode_refresh_claims(self, refresh_token: str) -> dict[str, Any]:
        if len(refresh_token) > self.refresh_token_max_length:
            raise HTTPException(401, "Invalid refresh token")
        decoded = decode_token(self.security, refresh_token)
        if not decoded or decoded.get("type") != "refresh":
            raise HTTPException(401, "Invalid refresh token")
        return decoded

    def _decode_family_claims(self, token: str) -> dict[str, Any]:
        """Verify a family reference without requiring a live JWT expiry."""

        if len(token) > self.refresh_token_max_length:
            raise HTTPException(401, "Invalid refresh token")
        decoded = decode_token(self.security, token, verify_exp=False)
        if not decoded or decoded.get("type") not in {
            "refresh",
            "browser_session_family",
        }:
            raise HTTPException(401, "Invalid refresh token")
        return decoded

    async def rotate_session(
        self,
        refresh_token: str,
        db: AsyncSession,
        *,
        client: SessionClient | None = None,
    ) -> tuple[Any, str, datetime]:
        decoded = self._decode_refresh_claims(refresh_token)
        token_id = decoded.get("jti")
        raw_session_id = decoded.get("sid")
        if not isinstance(token_id, str) or not token_id:
            raise HTTPException(401, "Invalid refresh token")
        try:
            user_id = self.parse_user_id(decoded["sub"])
            session_id = self.parse_session_id(raw_session_id)
        except KeyError, InvalidEntityId, ValueError, TypeError:
            raise HTTPException(401, "Invalid refresh token")

        next_token_id = self._next_token_id(token_id, session_id)
        now = datetime.now(timezone.utc)
        rotation_row = (
            await db.execute(
                update(self.session_model)
                .where(
                    self.session_model.id == session_id,
                    self.session_model.user_id == user_id,
                    self.session_model.current_jti_hash == self._jti_hash(token_id),
                    self.session_model.revoked_at.is_(None),
                    self.session_model.expires_at > now,
                )
                .values(
                    current_jti_hash=self._jti_hash(next_token_id),
                    updated_at=now,
                    **self._client_values(client),
                )
                .returning(
                    self.session_model.user_id,
                    self.session_model.expires_at,
                )
            )
        ).one_or_none()
        if rotation_row is None:
            # End the failed CAS transaction before the family kill-switch so
            # rollback cannot discard revocation of a reused token family.
            await db.rollback()
            rotation_row = await self._just_replaced(
                session_id, user_id, next_token_id, now, db
            )
        if rotation_row is None:
            await db.execute(
                update(self.session_model)
                .where(
                    self.session_model.id == session_id,
                    self.session_model.user_id == user_id,
                )
                .values(
                    revoked_at=func.coalesce(self.session_model.revoked_at, now),
                    updated_at=now,
                )
            )
            await db.commit()
            raise HTTPException(401, "Invalid refresh token")
        rotated_user_id, raw_family_expiry = rotation_row
        family_expires_at = self._as_utc(raw_family_expiry)

        user = (
            await db.execute(
                select(self.user_model).where(self.user_model.id == rotated_user_id)
            )
        ).scalar_one_or_none()
        if user is None:
            await db.rollback()
            raise HTTPException(401, "User not found")
        if is_account_disabled(user):
            await db.rollback()
            raise HTTPException(401, "Account disabled")
        await db.commit()
        next_refresh_token = make_refresh_token(
            self.security,
            user.id,
            token_id=next_token_id,
            session_id=session_id,
            expires_at=family_expires_at,
        )
        return user, next_refresh_token, family_expires_at

    async def revoke_session(
        self,
        refresh_token: str,
        db: AsyncSession,
    ) -> str | None:
        """Revoke every in-flight generation of the signed token family.

        Answers how the session had signed in (``auth_method``) when this
        call ended it, with ``BrowserSessionSignInMixin``; None otherwise.
        """

        try:
            decoded = self._decode_family_claims(refresh_token)
            user_id = self.parse_user_id(decoded["sub"])
            session_id = self.parse_session_id(decoded["sid"])
        except HTTPException, KeyError, InvalidEntityId, ValueError, TypeError:
            return None
        statement = (
            update(self.session_model)
            .where(
                self.session_model.id == session_id,
                self.session_model.user_id == user_id,
                self.session_model.revoked_at.is_(None),
            )
            .values(revoked_at=func.now(), updated_at=func.now())
        )
        method = None
        if self.records_sign_in:
            method = (
                await db.execute(statement.returning(self.session_model.auth_method))
            ).scalar_one_or_none()
        else:
            await db.execute(statement)
        await db.commit()
        return method

    async def change_password(
        self,
        user_id: EntityId,
        session_id: EntityId,
        *,
        verified_hash: str,
        new_hash: str,
        db: AsyncSession,
        revoke_api_tokens: bool = False,
    ) -> bool:
        """Store ``new_hash`` and revoke the user's other sessions atomically.

        With ``revoke_api_tokens`` (the user's choice for this change) or
        ``revoke_tokens_on_password_change`` (the application's) the user's
        API tokens are deleted in the same transaction.

        The password is replaced only while it still is ``verified_hash`` and
        the calling session is still live, both checked by the ``UPDATE``
        itself: a session revoked, or a password changed, while the new hash
        was being computed makes this return False with nothing written.
        """

        now = datetime.now(timezone.utc)
        users, sessions = self.user_model, self.session_model
        calling_session_live = (
            select(sessions.id)
            .where(
                sessions.id == session_id,
                sessions.user_id == user_id,
                sessions.revoked_at.is_(None),
                sessions.expires_at > now,
            )
            .exists()
        )
        try:
            changed = await db.execute(
                update(users)
                .where(
                    users.id == user_id,
                    users.password_hash == verified_hash,
                    calling_session_live,
                )
                .values(password_hash=new_hash)
                .execution_options(synchronize_session=False)
            )
            if changed.rowcount != 1:
                await db.rollback()
                return False
            await db.execute(
                update(sessions)
                .where(
                    sessions.user_id == user_id,
                    sessions.id != session_id,
                    sessions.revoked_at.is_(None),
                )
                .values(revoked_at=now, updated_at=now)
            )
            if revoke_api_tokens or self.revoke_tokens_on_password_change:
                await self._revoke_api_tokens(user_id, db)
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        return True

    async def session_is_live(
        self,
        user_id: EntityId,
        session_id: EntityId,
        db: AsyncSession,
    ) -> bool:
        now = datetime.now(timezone.utc)
        live = (
            await db.execute(
                select(self.session_model.id).where(
                    self.session_model.id == session_id,
                    self.session_model.user_id == user_id,
                    self.session_model.revoked_at.is_(None),
                    self.session_model.expires_at > now,
                )
            )
        ).scalar_one_or_none()
        await db.rollback()
        return live is not None

    async def revoke_all_sessions(
        self,
        user_id: EntityId,
        db: AsyncSession,
    ) -> None:
        now = datetime.now(timezone.utc)
        await db.execute(
            update(self.session_model)
            .where(
                self.session_model.user_id == user_id,
                self.session_model.revoked_at.is_(None),
            )
            .values(revoked_at=now, updated_at=now)
        )
        if self.revoke_tokens_on_revoke_all:
            await self._revoke_api_tokens(user_id, db)
        await delete_user_push_subscriptions(db, self.push_subscription_model, user_id)
        await db.commit()

    async def list_sessions(
        self,
        user_id: EntityId,
        current_session_id: EntityId,
        db: AsyncSession,
    ) -> list[dict[str, Any]]:
        """The user's live sessions: the calling one first, then by last activity."""

        sessions = self.session_model
        now = datetime.now(timezone.utc)
        rows = (
            (
                await db.execute(
                    select(sessions)
                    .where(
                        sessions.user_id == user_id,
                        sessions.revoked_at.is_(None),
                        sessions.expires_at > now,
                    )
                    .order_by(sessions.updated_at.desc(), sessions.id.desc())
                )
            )
            .scalars()
            .all()
        )
        records_client = self.records_client
        records_sign_in = self.records_sign_in
        listed: list[dict[str, Any]] = []
        for row in rows:
            user_agent = row.user_agent if records_client else None
            parsed = parse_user_agent(user_agent)
            created_at = self._as_utc(row.created_at)
            last_active_at = self._as_utc(row.updated_at or row.created_at)
            # A method this kit does not know (written by a later one) lists as none.
            method = row.auth_method if records_sign_in else None
            if method not in SIGN_IN_METHODS:
                method = None
            listed.append(
                {
                    "id": str(row.id),
                    "current": row.id == current_session_id,
                    "created_at": created_at,
                    "last_active_at": max(created_at, last_active_at),
                    "expires_at": self._as_utc(row.expires_at),
                    "ip_address": row.ip_address if records_client else None,
                    "user_agent": user_agent,
                    "browser": parsed.browser,
                    "os": parsed.os,
                    "device": parsed.device,
                    "auth_method": method,
                    "auth_provider": row.auth_provider if method == SIGN_IN_SSO else None,
                }
            )
        await db.rollback()
        listed.sort(key=lambda session: not session["current"])
        return listed

    async def revoke_owned_session(
        self,
        user_id: EntityId,
        session_id: EntityId,
        db: AsyncSession,
    ) -> bool:
        """Revoke one live session of ``user_id``; False when it has none by that id."""

        sessions = self.session_model
        now = datetime.now(timezone.utc)
        revoked = await db.execute(
            update(sessions)
            .where(
                sessions.id == session_id,
                sessions.user_id == user_id,
                sessions.revoked_at.is_(None),
                sessions.expires_at > now,
            )
            .values(revoked_at=now, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        return revoked.rowcount == 1

    async def revoke_other_sessions(
        self,
        user_id: EntityId,
        keep_session_id: EntityId,
        db: AsyncSession,
    ) -> int:
        """Revoke every live session of ``user_id`` but ``keep_session_id``."""

        sessions = self.session_model
        now = datetime.now(timezone.utc)
        revoked = await db.execute(
            update(sessions)
            .where(
                sessions.user_id == user_id,
                sessions.id != keep_session_id,
                sessions.revoked_at.is_(None),
                sessions.expires_at > now,
            )
            .values(revoked_at=now, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        return int(revoked.rowcount or 0)
