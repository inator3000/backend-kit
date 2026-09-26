"""Stateful browser-session runtime used by :mod:`inator_backend_kit.auth`.

The public auth module owns FastAPI route composition and keeps the historical
endpoint closures stable.  This private engine owns refresh-family persistence,
cookie handling and token rotation so those security-sensitive operations can
be reviewed and tested as one bounded unit.
"""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from math import ceil
from typing import Any

from fastapi import HTTPException, Request, Response
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ._auth_browser import BrowserSessionConfig, _normalize_browser_origin
from .api_models import AuthAccessTokenOut, AuthTokensOut
from .ids import EntityId, EntityIdParser, InvalidEntityId
from .security import (
    SecurityConfig,
    decode_token,
    make_access_token,
    make_refresh_token,
    make_session_family_hint,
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
        try:
            normalized = _normalize_browser_origin(origin)
        except TypeError, ValueError:
            raise HTTPException(403, "Origin not allowed")
        allowed = set(self.config.allowed_origins)
        if self.config.public_origin is not None:
            allowed.add(self.config.public_origin)
        else:
            request_origin = f"{request.url.scheme}://{request.url.netloc}"
            allowed.add(_normalize_browser_origin(request_origin))
        if normalized not in allowed:
            raise HTTPException(403, "Origin not allowed")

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
    ) -> AuthAccessTokenOut | AuthTokensOut:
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
        if self.config.allow_legacy_body_refresh:
            return AuthTokensOut(
                access_token=access_token,
                refresh_token=make_refresh_token(
                    self.security,
                    user_id,
                    expires_at=refresh_expires_at,
                ),
            )
        return AuthAccessTokenOut(access_token=access_token)

    @staticmethod
    def _jti_hash(token_id: str) -> str:
        return sha256(token_id.encode("utf-8")).hexdigest()

    async def new_session(
        self,
        user_id: EntityId,
        db: AsyncSession,
        *,
        expires_at: datetime | None = None,
    ) -> tuple[str, datetime]:
        family_expires_at = self._as_utc(expires_at or self._new_family_expiry())
        if family_expires_at <= datetime.now(timezone.utc):
            raise HTTPException(401, "Invalid refresh token")
        token_id = secrets.token_urlsafe(32)
        session = self.session_model(
            user_id=user_id,
            current_jti_hash=self._jti_hash(token_id),
            expires_at=family_expires_at,
            revoked_at=None,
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

    @staticmethod
    def _refresh_claim_expiry(decoded: dict[str, Any]) -> datetime:
        raw_expiry = decoded.get("exp")
        if isinstance(raw_expiry, bool) or not isinstance(raw_expiry, int | float):
            raise HTTPException(401, "Invalid refresh token")
        try:
            return datetime.fromtimestamp(raw_expiry, timezone.utc)
        except OverflowError, OSError, ValueError:
            raise HTTPException(401, "Invalid refresh token")

    async def _user_from_refresh_claims(
        self,
        decoded: dict[str, Any],
        db: AsyncSession,
    ) -> Any:
        try:
            user_id = self.parse_user_id(decoded["sub"])
        except KeyError, InvalidEntityId, ValueError, TypeError:
            raise HTTPException(401, "Invalid refresh token")
        user = (
            await db.execute(
                select(self.user_model).where(self.user_model.id == user_id)
            )
        ).scalar_one_or_none()
        if not user:
            raise HTTPException(401, "User not found")
        return user

    async def rotate_session(
        self,
        refresh_token: str,
        db: AsyncSession,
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

        next_token_id = secrets.token_urlsafe(32)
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
        await db.commit()
        next_refresh_token = make_refresh_token(
            self.security,
            user.id,
            token_id=next_token_id,
            session_id=session_id,
            expires_at=family_expires_at,
        )
        return user, next_refresh_token, family_expires_at

    async def migrate_legacy_refresh(
        self,
        refresh_token: str,
        db: AsyncSession,
    ) -> tuple[Any, str, datetime]:
        decoded = self._decode_refresh_claims(refresh_token)
        if decoded.get("jti") is not None or decoded.get("sid") is not None:
            raise HTTPException(401, "Invalid refresh token")
        user = await self._user_from_refresh_claims(decoded, db)
        next_refresh_token, family_expires_at = await self.new_session(
            user.id,
            db,
            expires_at=self._refresh_claim_expiry(decoded),
        )
        await db.commit()
        return user, next_refresh_token, family_expires_at

    async def revoke_session(
        self,
        refresh_token: str,
        db: AsyncSession,
    ) -> None:
        """Revoke every in-flight generation of the signed token family."""

        try:
            decoded = self._decode_family_claims(refresh_token)
            user_id = self.parse_user_id(decoded["sub"])
            session_id = self.parse_session_id(decoded["sid"])
        except HTTPException, KeyError, InvalidEntityId, ValueError, TypeError:
            return
        await db.execute(
            update(self.session_model)
            .where(
                self.session_model.id == session_id,
                self.session_model.user_id == user_id,
                self.session_model.revoked_at.is_(None),
            )
            .values(revoked_at=func.now(), updated_at=func.now())
        )
        await db.commit()

    async def change_password(
        self,
        user_id: EntityId,
        session_id: EntityId,
        *,
        verified_hash: str,
        new_hash: str,
        db: AsyncSession,
    ) -> bool:
        """Store ``new_hash`` and revoke the user's other sessions atomically.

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
        await db.commit()
