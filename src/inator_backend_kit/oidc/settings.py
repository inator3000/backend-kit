"""Single sign-on settings kept in the application's ``KitSettingMixin`` table.

- ``oidc.provider``: ``{"slug", "label", "issuer", "client_id", "enabled"}``,
  what an admin fills in at ``/admin/sso``. No row: no provider.
- ``oidc.registration``: ``"on"`` creates an account on the first sign-in of
  an identity nobody linked yet; ``"off"`` (no row) refuses it.

The client secret is not here: it comes from the environment
(``OIDC_CLIENT_SECRET``) and no route returns it.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession

PROVIDER_KEY = "oidc.provider"
REGISTRATION_KEY = "oidc.registration"
REGISTRATION_VALUES = ("off", "on")
SLUG_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?")
LABEL_MAX_LENGTH = 64
ISSUER_MAX_LENGTH = 512
CLIENT_ID_MAX_LENGTH = 255


@dataclass(frozen=True)
class ProviderSettings:
    slug: str
    label: str
    issuer: str
    client_id: str
    enabled: bool = False

    def as_json(self) -> dict[str, Any]:
        return asdict(self)


def provider_settings_problem(
    settings: ProviderSettings, *, allow_insecure_issuer: bool = False
) -> str | None:
    """Why these settings cannot be stored, in words for the admin; None if fine."""

    if not SLUG_PATTERN.fullmatch(settings.slug):
        return "The short name takes 1 to 32 lowercase letters, digits or hyphens"
    if not settings.label.strip() or len(settings.label) > LABEL_MAX_LENGTH:
        return f"The provider name takes 1 to {LABEL_MAX_LENGTH} characters"
    if not settings.client_id.strip() or len(settings.client_id) > CLIENT_ID_MAX_LENGTH:
        return f"The client ID takes 1 to {CLIENT_ID_MAX_LENGTH} characters"
    if len(settings.issuer) > ISSUER_MAX_LENGTH:
        return f"The issuer URL takes at most {ISSUER_MAX_LENGTH} characters"
    parts = urlsplit(settings.issuer)
    schemes = ("https", "http") if allow_insecure_issuer else ("https",)
    if parts.scheme not in schemes or not parts.hostname:
        return "The issuer URL must be an https:// URL"
    if parts.query or parts.fragment or parts.username or parts.password:
        return "The issuer URL takes no query, fragment or credentials"
    return None


def _provider_from_json(value: Any) -> ProviderSettings | None:
    if not isinstance(value, dict):
        return None
    try:
        settings = ProviderSettings(
            slug=str(value["slug"]),
            label=str(value["label"]),
            issuer=str(value["issuer"]),
            client_id=str(value["client_id"]),
            enabled=value.get("enabled") is True,
        )
    except KeyError:
        return None
    # A row written by hand that the admin page could not have stored counts
    # as no provider, as kit_settings does with an unknown value.
    if provider_settings_problem(settings, allow_insecure_issuer=True) is not None:
        return None
    return settings


async def read_provider(db: AsyncSession, setting_model: type) -> ProviderSettings | None:
    row = await db.get(setting_model, PROVIDER_KEY)
    return _provider_from_json(row.value) if row is not None else None


async def read_registration(db: AsyncSession, setting_model: type) -> bool:
    row = await db.get(setting_model, REGISTRATION_KEY)
    return row is not None and row.value == "on"


async def _put(db: AsyncSession, setting_model: type, key: str, value: Any) -> None:
    row = await db.get(setting_model, key)
    if row is None:
        db.add(setting_model(key=key, value=value))
    else:
        row.value = value


async def write_provider(
    db: AsyncSession, setting_model: type, settings: ProviderSettings
) -> None:
    await _put(db, setting_model, PROVIDER_KEY, settings.as_json())


async def write_registration(db: AsyncSession, setting_model: type, on: bool) -> None:
    await _put(db, setting_model, REGISTRATION_KEY, "on" if on else "off")
