"""Private validation models and schema synthesis for the auth router."""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal, Optional

from fastapi import HTTPException
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    TypeAdapter,
    ValidationError,
    create_model,
)


USERNAME_MIN_LENGTH = 2
USERNAME_MAX_LENGTH = 64
USERNAME_PATTERN = r"^[a-z0-9](?:[a-z0-9._-]*[a-z0-9])$"
PASSWORD_MIN_LENGTH = 6
BCRYPT_PASSWORD_MAX_BYTES = 72
REFRESH_TOKEN_MAX_LENGTH = 4096
INVITE_CODE_MAX_LENGTH = 64
AUTH_PROFILE_FIELD_MAX_LENGTHS = {
    "email": 255,
    "avatar_url": 2048,
    "locale": 16,
}


class _RefreshIn(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=REFRESH_TOKEN_MAX_LENGTH)


class _LogoutOut(BaseModel):
    ok: Literal[True]


def _canonicalize_username_input(value: Any) -> Any:
    """Canonicalize a registration username before Pydantic constraints."""

    return value.strip().lower() if isinstance(value, str) else value


def _validate_password_bytes(value: str) -> str:
    """Reject passwords that bcrypt 5 cannot hash without truncation."""

    if len(value.encode("utf-8")) > BCRYPT_PASSWORD_MAX_BYTES:
        raise ValueError(
            f"Password must be at most {BCRYPT_PASSWORD_MAX_BYTES} UTF-8 bytes"
        )
    return value


_RegisterUsername = Annotated[
    str,
    Field(
        min_length=USERNAME_MIN_LENGTH,
        max_length=USERNAME_MAX_LENGTH,
        pattern=USERNAME_PATTERN,
    ),
    BeforeValidator(_canonicalize_username_input),
]
_RegisterPassword = Annotated[
    str,
    Field(min_length=PASSWORD_MIN_LENGTH, max_length=BCRYPT_PASSWORD_MAX_BYTES),
    AfterValidator(_validate_password_bytes),
]
_LoginUsername = Annotated[
    str,
    Field(min_length=USERNAME_MIN_LENGTH, max_length=USERNAME_MAX_LENGTH),
    BeforeValidator(_canonicalize_username_input),
]
_LoginPassword = Annotated[
    str,
    Field(min_length=1, max_length=BCRYPT_PASSWORD_MAX_BYTES),
    AfterValidator(_validate_password_bytes),
]


class _LoginIn(BaseModel):
    username: _LoginUsername
    password: _LoginPassword


class _PasswordChangeIn(BaseModel):
    current_password: _LoginPassword
    # Checked against the registration policy in the route, so a refusal
    # carries the kit's stable error code instead of a validation list.
    new_password: str


_REGISTER_PASSWORD_POLICY: TypeAdapter[str] = TypeAdapter(_RegisterPassword)


def _meets_password_policy(value: str) -> bool:
    """True when registration would accept ``value`` as a password."""

    try:
        _REGISTER_PASSWORD_POLICY.validate_python(value)
    except ValidationError:
        return False
    return True


def _normalize_username(value: str, *, require_path_safe: bool = False) -> str:
    """Return the canonical, case-insensitive username stored by new users."""

    normalized = value.strip().lower()
    if not USERNAME_MIN_LENGTH <= len(normalized) <= USERNAME_MAX_LENGTH:
        raise HTTPException(
            422,
            f"Username must contain between {USERNAME_MIN_LENGTH} and "
            f"{USERNAME_MAX_LENGTH} characters",
        )
    if require_path_safe and re.fullmatch(USERNAME_PATTERN, normalized) is None:
        raise HTTPException(
            422,
            "Username may contain only letters, numbers, dots, underscores, "
            "and hyphens, and must start and end with a letter or number",
        )
    return normalized


def _build_register_schema(
    extra_fields: list[str], invite_required: bool
) -> type[BaseModel]:
    """Synthesize the project-specific registration request model."""

    field_map: dict[str, tuple[type, Any]] = {
        "username": (_RegisterUsername, ...),
        "password": (_RegisterPassword, ...),
    }
    if invite_required:
        field_map["invite_code"] = (
            str,
            Field(..., min_length=1, max_length=INVITE_CODE_MAX_LENGTH),
        )
    for name in extra_fields:
        max_length = AUTH_PROFILE_FIELD_MAX_LENGTHS.get(name)
        field_map[name] = (
            Optional[str],
            Field(default=None, max_length=max_length),
        )

    return create_model(
        "RegisterIn",
        __module__="inator_backend_kit.auth",
        **{
            key: (field_type, default)
            for key, (field_type, default) in field_map.items()
        },
    )


# These models historically lived in the public facade. Preserve their symbol
# names for OpenAPI and compiled runtime contracts while keeping implementation
# ownership private.
for _symbol in (
    _RefreshIn,
    _LogoutOut,
    _LoginIn,
    _canonicalize_username_input,
    _validate_password_bytes,
    _normalize_username,
    _build_register_schema,
):
    _symbol.__module__ = "inator_backend_kit.auth"
