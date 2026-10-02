"""The release canary: one account a release smoke signs in with.

ci-kit's tagged-release smoke starts the image under release on an empty
database of its own, seeds this account into it, and signs in with it as a
browser would, so an image whose sign-in is broken is not published::

    python -m inator_backend_kit.release_canary app.main:auth

The argument names the application's ``create_auth_bundle(...)`` result (or a
``ReleaseCanary``) as ``<module>:<attribute>``. The account is made the way
registration makes one, minus the invite: the application's user model, its
username and password rules, its registration hook (a personal workspace, for
example) and one unit of work. The credentials come from
``RELEASE_CANARY_USERNAME`` and ``RELEASE_CANARY_PASSWORD``.

Running it again changes nothing. An account that already answers to the
username is kept only if the password signs in to it; any other is refused
untouched, so the command never takes over an account it cannot prove is the
canary. It prints the account's id and whether it was created, never a
credential.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from importlib import import_module
import json
import os
import sys
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ._auth_models import _meets_password_policy, _normalize_username
from .database_errors import is_unique_violation
from .security import PasswordWorkLimiter, hash_password, verify_password
from .uow import SQLAlchemyUnitOfWork

USERNAME_ENV = "RELEASE_CANARY_USERNAME"
PASSWORD_ENV = "RELEASE_CANARY_PASSWORD"


class ReleaseCanaryError(RuntimeError):
    """The canary account could not be seeded; never carries a credential."""


@dataclass(frozen=True)
class ReleaseCanarySeed:
    user_id: str
    created: bool


@dataclass(frozen=True)
class ReleaseCanary:
    """Seeds the canary account through an application's own auth wiring.

    ``create_auth_bundle`` builds one from the same user model, registration
    hook and password worker its routes use; ``AuthBundle.release_canary``.
    """

    user_model: type
    session_factory: Callable[[], Any]
    after_register_fn: Callable[[Any, AsyncSession], Awaitable[Any]] | None = None
    password_work_limiter: PasswordWorkLimiter = field(default_factory=PasswordWorkLimiter)

    async def seed(self, username: str, password: str) -> ReleaseCanarySeed:
        """Create the account, or confirm the existing one is the canary."""
        try:
            normalized = _normalize_username(username, require_path_safe=True)
        except HTTPException as exc:
            raise ReleaseCanaryError(
                f"{USERNAME_ENV} is not a username registration accepts: {exc.detail}"
            ) from None
        if not _meets_password_policy(password):
            raise ReleaseCanaryError(
                f"{PASSWORD_ENV} does not meet the registration password policy"
            )
        existing = await self._existing(normalized)
        if existing is None:
            password_hash = await self.password_work_limiter.run(hash_password, password)
            try:
                return await self._create(normalized, password_hash)
            except IntegrityError as exc:
                # Another seed (or a registration) took the name meanwhile:
                # judge that account like any existing one.
                if not is_unique_violation(exc):
                    raise
                existing = await self._existing(normalized)
                if existing is None:
                    raise
        user_id, password_hash = existing
        if not await self.password_work_limiter.run(verify_password, password, password_hash):
            raise ReleaseCanaryError(
                "an account already answers to the canary username and the canary "
                "password does not sign in to it; nothing was changed"
            )
        return ReleaseCanarySeed(user_id=str(user_id), created=False)

    def _by_username(self, normalized: str) -> Any:
        users = self.user_model
        return (
            select(users.id, users.password_hash)
            .where(func.lower(func.trim(users.username)) == normalized)
            .limit(2)
        )

    async def _existing(self, normalized: str) -> tuple[Any, str] | None:
        async with self.session_factory() as session:
            rows = (await session.execute(self._by_username(normalized))).all()
        if len(rows) > 1:
            raise ReleaseCanaryError(
                "more than one account answers to the canary username; nothing was changed"
            )
        return (rows[0].id, rows[0].password_hash) if rows else None

    async def _create(self, normalized: str, password_hash: str) -> ReleaseCanarySeed:
        async with self.session_factory() as session:
            async with SQLAlchemyUnitOfWork(session) as unit_of_work:
                user = self.user_model(username=normalized, password_hash=password_hash)
                session.add(user)
                await session.flush()
                if self.after_register_fn is not None:
                    await self.after_register_fn(user, session)
                user_id = user.id
                await unit_of_work.commit()
        return ReleaseCanarySeed(user_id=str(user_id), created=True)


def _resolve(target: str) -> ReleaseCanary:
    module_name, _, attribute_path = target.partition(":")
    if not module_name or not attribute_path:
        raise ReleaseCanaryError(f"name the auth bundle as <module>:<attribute>, not {target!r}")
    value: Any = import_module(module_name)
    for attribute in attribute_path.split("."):
        value = getattr(value, attribute)
    if isinstance(value, ReleaseCanary):
        return value
    canary = getattr(value, "release_canary", None)
    if isinstance(canary, ReleaseCanary):
        return canary
    raise ReleaseCanaryError(
        f"{target} is neither a ReleaseCanary nor an auth bundle with one; "
        "build it with create_auth_bundle from create_backend_dependencies"
    )


async def _dispose(canary: ReleaseCanary) -> None:
    engine = getattr(canary.session_factory, "kw", {}).get("bind")
    dispose = getattr(engine, "dispose", None)
    if dispose is not None:
        await dispose()


async def _seed(canary: ReleaseCanary, username: str, password: str) -> ReleaseCanarySeed:
    try:
        return await canary.seed(username, password)
    finally:
        await _dispose(canary)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m inator_backend_kit.release_canary",
        description="Seed the release canary account through the application's auth.",
    )
    parser.add_argument("auth", help="<module>:<attribute> of the application's auth bundle")
    arguments = parser.parse_args(argv)
    username = os.environ.get(USERNAME_ENV, "")
    password = os.environ.get(PASSWORD_ENV, "")
    try:
        if not username.strip() or not password:
            raise ReleaseCanaryError(f"{USERNAME_ENV} and {PASSWORD_ENV} must both be set")
        canary = _resolve(arguments.auth)
        seeded = asyncio.run(_seed(canary, username, password))
    except (ReleaseCanaryError, ImportError, AttributeError) as error:
        print(f"release canary: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"user_id": seeded.user_id, "created": seeded.created}))
    return 0


if __name__ == "__main__":
    # ``python -m`` runs this file as ``__main__``, a second copy of the module
    # whose ``ReleaseCanary`` is not the class the application's bundle holds.
    # Run the package's own copy instead.
    from inator_backend_kit.release_canary import main as _package_main

    raise SystemExit(_package_main())
