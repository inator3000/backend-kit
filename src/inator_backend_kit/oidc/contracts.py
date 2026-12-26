"""The single sign-on routes' request and response models."""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import Field

from ..api_models import StrictResponseModel
from ..validation import StrictRequestModel


class PasswordConfirmIn(StrictRequestModel):
    current_password: str = Field(min_length=1, max_length=72)


class SignInProviderOut(StrictResponseModel):
    slug: str
    label: str
    start_url: str


class SignInOptionsOut(StrictResponseModel):
    password_login: bool
    providers: list[SignInProviderOut]


class IdentityOut(StrictResponseModel):
    id: str
    provider: str
    label: str
    email: Optional[str]
    created_at: Optional[datetime]
    last_login_at: Optional[datetime]
    can_unlink: bool


class SignInMethodsOut(StrictResponseModel):
    has_password: bool
    # Password sign-in for the instance (PASSWORD_LOGIN, guard applied).
    password_login_instance: bool
    # The password may go: a linked identity at the enabled provider remains.
    can_remove_password: bool
    identities: list[IdentityOut]
    # The providers one may link (enabled, not linked yet).
    linkable: list[SignInProviderOut]


class AuthorizeUrlOut(StrictResponseModel):
    authorize_url: str


class BackchannelLogoutRefusedOut(StrictResponseModel):
    """What the provider is told when its logout token is refused (the error
    JSON of OAuth 2.0, not the application's ``detail``)."""

    error: str
    error_description: str


class AdminSsoOut(StrictResponseModel):
    """What the environment configured; nothing here is editable."""

    configured: bool
    enabled: bool
    label: Optional[str]
    issuer: Optional[str]
    client_id: Optional[str]
    client_secret_set: bool
    redirect_uri: str
    registration: bool
    # PASSWORD_LOGIN as set, and whether password sign-in is on in effect.
    password_login: bool
    password_login_effective: bool
    # Why PASSWORD_LOGIN=off is not in effect yet; None when it is (or is on).
    password_login_lockout: Optional[str]
    # Enabled accounts with no identity at the enabled provider: while
    # password sign-in is off in effect, none of them can sign in.
    accounts_without_sso: int
    break_glass: bool


class AdminSsoTestOut(StrictResponseModel):
    ok: bool
    issuer: str
    algorithms: list[str] = []
    error: Optional[str] = None
