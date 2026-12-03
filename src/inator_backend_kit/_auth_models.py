"""Private validation models and schema synthesis for the auth router."""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal, Optional
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    StrictBool,
    TypeAdapter,
    WithJsonSchema,
    ValidationError,
    create_model,
)

from .api_models import StrictResponseModel
from .preferences import LocaleTag
from .validation import storable_text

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


def _validate_avatar_url(value: str) -> str:
    """Accept only an absolute ``https`` URL (or an empty value).

    Other members' browsers load the avatar. Plain ``http`` leaks the viewer
    to the network, and other schemes are no image a browser should fetch.
    """

    if not value:
        return value
    try:
        parsed = urlsplit(value)
        parsed.port
    except ValueError as exc:
        raise ValueError("avatar_url must be an https URL") from exc
    if (
        value != value.strip()
        or parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("avatar_url must be an https URL")
    return value


_PROFILE_FIELD_VALIDATORS = {"avatar_url": AfterValidator(_validate_avatar_url)}


def _profile_field_type(name: str, *, nullable: bool) -> Any:
    """The request type of one editable profile field: one line of text a
    database can store, plus the field's own check."""

    validator = _PROFILE_FIELD_VALIDATORS.get(name)
    field_type: Any = (
        Annotated[str, storable_text(single_line=True)]
        if validator is None
        else Annotated[str, storable_text(single_line=True), validator]
    )
    if not nullable:
        return field_type
    # A blank nullable field is no value: a client that sends "" for an
    # empty email stored "", and the next account doing so was refused as
    # a taken username or email.
    return Annotated[Optional[field_type], BeforeValidator(_blank_as_none)]


def _blank_as_none(value: Any) -> Any:
    return None if isinstance(value, str) and not value.strip() else value


class _RefreshIn(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=REFRESH_TOKEN_MAX_LENGTH)


class _LogoutOut(StrictResponseModel):
    ok: Literal[True]
    # Where the browser goes next to sign out at the single sign-on provider
    # too (``POST /auth/logout`` of a session single sign-on started). Left
    # out of the answer otherwise: the sign-out is complete, and the body is
    # ``{"ok": true}`` as it always was.
    provider_logout_url: str | None = None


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
    # Looked up as given: a NUL would reach PostgreSQL and answer 500.
    storable_text(single_line=True),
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
    # The user's choice to end every API token with the change. Strict: only
    # a JSON boolean, never a string such as "false", decides a deletion.
    revoke_api_tokens: StrictBool = False


class _PasswordResetIn(BaseModel):
    code: Annotated[str, Field(min_length=1, max_length=128)]
    # Checked against the registration policy in the route, as above.
    new_password: str


class RegistrationOut(BaseModel):
    """``GET /auth/registration``: what the sign-up page must ask for.

    ``mode`` is ``invite``, ``open``, ``closed``, or ``bootstrap`` while no
    account exists (the form asks for the bootstrap code).
    """

    mode: Literal["invite", "open", "closed", "bootstrap"]
    invite_code_prefix: str


_REGISTER_PASSWORD_POLICY: TypeAdapter[str] = TypeAdapter(_RegisterPassword)


_REGISTER_USERNAME_POLICY: TypeAdapter[str] = TypeAdapter(_RegisterUsername)

# The registration body publishes the policy in its schema, but the route
# checks it, so a refusal carries a stable error code instead of a
# validation list.
_RegisterUsernameInput = Annotated[
    str, WithJsonSchema(_REGISTER_USERNAME_POLICY.json_schema())
]
_RegisterPasswordInput = Annotated[
    str, WithJsonSchema(_REGISTER_PASSWORD_POLICY.json_schema())
]


def _registration_username(value: str) -> str | None:
    """The canonical username registration stores, or None when refused."""

    try:
        return _REGISTER_USERNAME_POLICY.validate_python(value)
    except ValidationError:
        return None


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
    extra_fields: list[str], invite_required: bool, *, invite_optional: bool = False
) -> type[BaseModel]:
    """Synthesize the project-specific registration request model."""

    field_map: dict[str, tuple[type, Any]] = {
        "username": (_RegisterUsernameInput, ...),
        "password": (_RegisterPasswordInput, ...),
    }
    if invite_required:
        # Only NUL is refused here: the route trims a pasted code's spaces
        # and line break before the lookup.
        field_map["invite_code"] = (
            Annotated[str, storable_text()],
            Field(..., min_length=1, max_length=INVITE_CODE_MAX_LENGTH),
        )
    elif invite_optional:
        # Open registration needs no code; the first account sends
        # BOOTSTRAP_CODE here, and invite mode still demands one.
        field_map["invite_code"] = (
            Optional[Annotated[str, storable_text()]],
            Field(default=None, max_length=INVITE_CODE_MAX_LENGTH),
        )
    # The new account's locale (a BCP 47 tag), for its Auto dates before its
    # browser's first report: for API clients and forms that name it; browsers
    # are covered by ``Accept-Language`` without it.
    field_map["locale"] = (Optional[LocaleTag], None)
    for name in extra_fields:
        max_length = AUTH_PROFILE_FIELD_MAX_LENGTHS.get(name)
        field_map[name] = (
            _profile_field_type(name, nullable=True),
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
