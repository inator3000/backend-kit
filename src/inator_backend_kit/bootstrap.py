"""The first account of an install: ``BOOTSTRAP_CODE`` from the environment.

An application opts in with ``create_auth_bundle(..., bootstrap=
bootstrap_from_env())``. Then, while the database has no user,
``POST /auth/register`` takes ``BOOTSTRAP_CODE`` in its ``invite_code``
field instead of an invite, compared in constant time, and the account it
makes is the instance's admin. Once a user exists the variable is ignored.

``setup_inator_app`` checks it at startup: no user and no code is a refusal
to start (:class:`BootstrapCodeRequired`), no user and a code shorter than
:data:`BOOTSTRAP_CODE_MIN_LENGTH` too (:class:`BootstrapCodeInvalid`), and a
code still set once users exist is one warning that it can go. Neither message carries the value, and
nothing generates one: a code printed at startup ends up in container logs,
which are kept, shipped and shared (why ``ensure_first_invite`` stopped
logging its invite). The operator chooses the value and puts it in the
environment like any other secret.
"""

from __future__ import annotations

import hmac
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ._auth_models import INVITE_CODE_MAX_LENGTH

BOOTSTRAP_CODE_ENV = "BOOTSTRAP_CODE"
# The code arrives in the register request's ``invite_code``, which carries
# at most this many characters.
BOOTSTRAP_CODE_MAX_LENGTH = INVITE_CODE_MAX_LENGTH
# The code makes its holder the instance's admin, and anyone can ask whether
# an install is still unclaimed; the only bound on guessing is the invite
# failure budget. Sixteen characters is half of ``openssl rand -hex 16``.
BOOTSTRAP_CODE_MIN_LENGTH = 16

logger = logging.getLogger("inator_backend_kit.bootstrap")


class BootstrapCodeRequired(RuntimeError):
    """The database has no user and ``BOOTSTRAP_CODE`` is not set."""


class BootstrapCodeInvalid(ValueError):
    """``BOOTSTRAP_CODE`` is a value no registration can carry."""


@dataclass(frozen=True)
class Bootstrap:
    """How the first account registers. ``code`` None: not configured."""

    code: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        # A blank code is no code: it must not open the install.
        if self.code is not None and not self.code.strip():
            object.__setattr__(self, "code", None)
        # Longer than a register request accepts, the code would let the
        # install start and then refuse every first registration. The
        # message names the bound, never the value.
        if self.code is not None and len(self.code) > BOOTSTRAP_CODE_MAX_LENGTH:
            raise BootstrapCodeInvalid(
                f"{BOOTSTRAP_CODE_ENV} is longer than {BOOTSTRAP_CODE_MAX_LENGTH} "
                "characters, more than a registration accepts; pick a shorter one"
            )

    def matches(self, typed: str | None) -> bool:
        """Whether ``typed`` is the code, compared in constant time."""

        if self.code is None or typed is None:
            return False
        # A code too short to stand guessing opens nothing, also where the
        # startup check did not run.
        if len(self.code) < BOOTSTRAP_CODE_MIN_LENGTH:
            return False
        return hmac.compare_digest(typed.strip().encode(), self.code.encode())


def bootstrap_from_env(environ: Mapping[str, str] | None = None) -> Bootstrap:
    """``Bootstrap`` from ``BOOTSTRAP_CODE``; unset, empty or blank is no code.

    A code longer than :data:`BOOTSTRAP_CODE_MAX_LENGTH` (64) characters
    raises :class:`BootstrapCodeInvalid`.
    """

    value = (os.environ if environ is None else environ).get(BOOTSTRAP_CODE_ENV, "")
    value = value.strip()
    return Bootstrap(code=value or None)


async def has_users(db: AsyncSession, user_model: type) -> bool:
    return (
        await db.execute(select(user_model.id).limit(1))
    ).first() is not None


async def check_bootstrap_at_startup(
    db: AsyncSession,
    user_model: type,
    bootstrap: Bootstrap,
    *,
    log_prefix: str = "[backend-kit]",
) -> None:
    """Refuse to start an install nobody can enter; say when the code can go."""

    users = await has_users(db, user_model)
    await db.rollback()
    if not users and bootstrap.code is None:
        raise BootstrapCodeRequired(
            f"{log_prefix} no users yet: set {BOOTSTRAP_CODE_ENV} in the "
            "environment to the code the first account registers with"
        )
    # Only while the code still opens the install: a short one left in the
    # environment of an instance with users is ignored, not a reason to stop.
    if not users and len(bootstrap.code) < BOOTSTRAP_CODE_MIN_LENGTH:
        raise BootstrapCodeInvalid(
            f"{log_prefix} {BOOTSTRAP_CODE_ENV} is shorter than "
            f"{BOOTSTRAP_CODE_MIN_LENGTH} characters, too easy to guess for the "
            "code that makes the admin; use `openssl rand -hex 16`"
        )
    if users and bootstrap.code is not None:
        logger.warning(
            "%s %s is set, but this instance has users, so it is ignored; "
            "remove it from the environment",
            log_prefix,
            BOOTSTRAP_CODE_ENV,
        )
