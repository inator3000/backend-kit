"""Instance settings the kit keeps in the database (``KitSettingMixin``).

An admin changes them at ``/admin/settings``; the auth and invites routers
read them on each request, so a change takes effect at once in every
process. A key without a row has its default: the behaviour of an
application before it had the table.

- ``registration.mode``: ``invite`` (an invite code is required), ``open``
  (anyone may register, no code) or ``closed`` (nobody may).
- ``invites.creators``: ``admins`` (the default: only admins create
  invites) or ``all`` (every user may). An instance that stored ``all``
  keeps it; an application without the table (nobody can choose) lets
  every user create them, as before.
- ``invites.default_expires_in``: no longer read or written; an invite
  lasts ``INVITE_TTL_DAYS`` from the environment. Rows an admin stored
  stay in the table until a later release removes the key.
- ``bootstrap.claim``: written once, in the transaction that registers the
  first account with ``BOOTSTRAP_CODE``. Its primary key admits one such
  transaction, so two simultaneous first registrations make one admin.

Environment variables stay for infrastructure and secrets
(``BOOTSTRAP_CODE`` is one) and for the invite lifetime
(``INVITE_TTL_DAYS``); nothing here comes from them.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

REGISTRATION_MODES = ("invite", "open", "closed")
INVITE_CREATORS = ("admins", "all")

REGISTRATION_MODE_KEY = "registration.mode"
INVITE_CREATORS_KEY = "invites.creators"
INVITE_DEFAULT_EXPIRES_IN_KEY = "invites.default_expires_in"
BOOTSTRAP_CLAIM_KEY = "bootstrap.claim"


@dataclass(frozen=True)
class InstanceSettings:
    registration_mode: str = "invite"
    invite_creators: str = "admins"
    # Deprecated: always None, the key is no longer read (INVITE_TTL_DAYS).
    invite_default_expires_in: str | None = None


_KEYS = {
    "registration_mode": REGISTRATION_MODE_KEY,
    "invite_creators": INVITE_CREATORS_KEY,
}
_CHOICES: dict[str, tuple[str, ...]] = {
    "registration_mode": REGISTRATION_MODES,
    "invite_creators": INVITE_CREATORS,
}


def _stored(field: str, value: Any) -> Any:
    """The stored value when it is one the kit accepts, else None."""

    if not isinstance(value, str):
        return None
    choices = _CHOICES.get(field)
    if choices is not None and value not in choices:
        return None
    return value


async def read_instance_settings(
    db: AsyncSession,
    setting_model: type | None,
    defaults: InstanceSettings = InstanceSettings(),
) -> InstanceSettings:
    """The settings in force: stored values over ``defaults``.

    Without a setting model every value is its default. A stored value the
    kit does not accept (written by hand) counts as absent.
    """

    if setting_model is None:
        return defaults
    rows = (
        await db.execute(
            select(setting_model.key, setting_model.value).where(
                setting_model.key.in_(tuple(_KEYS.values()))
            )
        )
    ).all()
    stored = {key: value for key, value in rows}
    changes = {}
    for field, key in _KEYS.items():
        value = _stored(field, stored.get(key))
        if value is not None:
            changes[field] = value
    return replace(defaults, **changes)


async def write_instance_settings(
    db: AsyncSession, setting_model: type, **values: str
) -> None:
    """Store the given settings (no commit). Unknown names raise ValueError."""

    for field, value in values.items():
        key = _KEYS.get(field)
        if key is None:
            raise ValueError(f"unknown instance setting {field!r}")
        if _stored(field, value) is None:
            raise ValueError(f"{field}={value!r} is not a value the kit accepts")
        row = await db.get(setting_model, key)
        if row is None:
            db.add(setting_model(key=key, value=value))
        else:
            row.value = value


def stage_bootstrap_claim(db: AsyncSession, setting_model: type, user_id: Any) -> None:
    """Add the bootstrap claim to the registering transaction.

    Its flush raises IntegrityError when another first registration claimed
    the instance already: the primary key admits one.
    """

    db.add(setting_model(key=BOOTSTRAP_CLAIM_KEY, value={"user_id": str(user_id)}))
