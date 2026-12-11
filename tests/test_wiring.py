from __future__ import annotations

from types import SimpleNamespace

import inator_backend_kit.wiring as wiring_module
import pytest
from pydantic import BaseModel, ValidationError

from inator_backend_kit.auth import BrowserSessionConfig
from inator_backend_kit.security import PasswordWorkLimiter
from inator_backend_kit._auth_models import _build_register_schema
from inator_backend_kit.wiring import (
    _apply_profile_update,
    _create_update_me_schema,
    create_auth_bundle,
    create_workspace_dependency_bundle,
)


class UpdateMe(BaseModel):
    email: str | None = None
    locale: str | None = None


def test_profile_patch_distinguishes_omitted_from_explicit_null() -> None:
    user = SimpleNamespace(email="old@example.test", locale="en-US")

    _apply_profile_update(
        user,
        UpdateMe(email=None),
        fields=("email", "locale"),
        uppercase=frozenset({"locale"}),
    )

    assert user.email is None
    assert user.locale == "en-US"


def test_profile_patch_uppercases_only_present_non_null_values() -> None:
    user = SimpleNamespace(email="old@example.test", locale="en-US")

    _apply_profile_update(
        user,
        UpdateMe(locale="uk-ua"),
        fields=("email", "locale"),
        uppercase=frozenset({"locale"}),
    )

    assert user.email == "old@example.test"
    assert user.locale == "UK-UA"


def test_update_schema_allows_only_declared_nullable_fields() -> None:
    schema = _create_update_me_schema(
        ("avatar_url", "locale", "email"),
        frozenset({"avatar_url", "email"}),
    )

    payload = schema(avatar_url=None, email=None)
    assert payload.model_dump(exclude_unset=True) == {
        "avatar_url": None,
        "email": None,
    }

    with pytest.raises(ValidationError):
        schema(locale=None)


def test_update_schema_matches_shared_profile_database_lengths() -> None:
    schema = _create_update_me_schema(
        ("avatar_url", "locale", "email"),
        frozenset({"avatar_url", "email"}),
    )

    longest_avatar = "https://a.example/" + "a" * (2048 - len("https://a.example/"))
    payload = schema(
        avatar_url=longest_avatar,
        locale="l" * 16,
        email="e" * 255,
    )
    assert len(payload.avatar_url or "") == 2048
    assert len(payload.locale) == 16
    assert len(payload.email or "") == 255

    for field, value in (
        ("avatar_url", longest_avatar + "a"),
        ("locale", "l" * 17),
        ("email", "e" * 256),
    ):
        with pytest.raises(ValidationError):
            schema(**{field: value})

    properties = schema.model_json_schema()["properties"]
    assert properties["avatar_url"]["anyOf"][0]["maxLength"] == 2048
    assert properties["locale"]["maxLength"] == 16
    assert properties["email"]["anyOf"][0]["maxLength"] == 255


def test_auth_bundle_forwards_registration_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = {}

    def capture_auth_router(config, *, prefix):
        captured["config"] = config
        captured["prefix"] = prefix
        return "auth-router"

    monkeypatch.setattr(wiring_module, "create_auth_router", capture_auth_router)
    monkeypatch.setattr(
        wiring_module,
        "create_tokens_router",
        lambda config, *, prefix: "tokens-router",
    )
    monkeypatch.setattr(
        wiring_module,
        "create_invites_router",
        lambda config: "invites-router",
    )
    dependencies = SimpleNamespace(
        get_db=lambda: None,
        get_jwt_user=lambda: None,
        security=SimpleNamespace(),
        user_id_parser=lambda value: value,
    )
    browser_session = BrowserSessionConfig()
    password_work_limiter = PasswordWorkLimiter(max_concurrency=2)

    bundle = create_auth_bundle(
        user_model=object,
        invite_model=object,
        token_model=object,
        dependencies=dependencies,
        token_prefix="mv_",
        profile_fields=(),
        registration_rate_limit_per_minute=3,
        registration_rate_limit_max_clients=27,
        login_rate_limit_per_minute=4,
        refresh_rate_limit_per_minute=5,
        browser_session=browser_session,
        password_work_limiter=password_work_limiter,
    )

    assert bundle.auth_router == "auth-router"
    assert bundle.tokens_router == "tokens-router"
    assert bundle.invites_router == "invites-router"
    assert captured["prefix"] == "/auth"
    assert captured["config"].registration_rate_limit_per_minute == 3
    assert captured["config"].registration_rate_limit_max_clients == 27
    assert captured["config"].login_rate_limit_per_minute == 4
    assert captured["config"].refresh_rate_limit_per_minute == 5
    assert captured["config"].browser_session is browser_session
    assert captured["config"].password_work_limiter is password_work_limiter
    assert bundle.password_work_limiter is password_work_limiter


def test_workspace_bundle_builds_dependency_wiring_without_router_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, object]] = []

    def current_workspace(config):
        calls.append(("workspace", config))
        return ("dependency", config.get_current_user)

    def provisioner(workspace_model, membership_model, *, name_fn):
        calls.append(("provisioner", (workspace_model, membership_model, name_fn)))
        return "provision"

    def me_extra(workspace_model, membership_model, **_avatars):
        calls.append(("me-extra", (workspace_model, membership_model)))
        return "me-extra"

    monkeypatch.setattr(wiring_module, "make_get_current_workspace", current_workspace)
    monkeypatch.setattr(
        wiring_module,
        "make_personal_workspace_provisioner",
        provisioner,
    )
    monkeypatch.setattr(wiring_module, "make_workspace_me_extra", me_extra)

    get_db = object()
    get_jwt_user = object()
    get_current_user = object()
    dependencies = SimpleNamespace(
        get_db=get_db,
        get_jwt_user=get_jwt_user,
        get_current_user=get_current_user,
    )
    def name_fn(_user):
        return "Personal"

    bundle = create_workspace_dependency_bundle(
        workspace_model=UpdateMe,
        membership_model=SimpleNamespace,
        dependencies=dependencies,
        personal_workspace_name=name_fn,
        header="X-Test-Workspace",
    )

    assert bundle.jwt_config.get_db is get_db
    assert bundle.jwt_config.get_current_user is get_jwt_user
    assert bundle.domain_config.get_current_user is get_current_user
    assert bundle.jwt_config.header == "X-Test-Workspace"
    assert bundle.get_jwt_workspace == ("dependency", get_jwt_user)
    assert bundle.get_current_workspace == ("dependency", get_current_user)
    assert bundle.provision_personal_workspace == "provision"
    assert bundle.workspace_me_extra == "me-extra"
    assert [name for name, _value in calls] == [
        "workspace",
        "workspace",
        "provisioner",
        "me-extra",
    ]
    assert not hasattr(bundle, "router")


@pytest.mark.parametrize(
    "avatar_url",
    [
        "http://tracker.example/pixel.png",
        "javascript:alert(1)",
        "data:image/png;base64,AAAA",
        "//tracker.example/pixel.png",
        "https:///pixel.png",
        "https://user:secret@avatars.example/me.png",
        "https://user@avatars.example/me.png",
        "https://avatars.example:99999/me.png",
        " https://avatars.example/me.png",
        "avatars.example/me.png",
    ],
)
def test_profile_avatar_must_be_an_https_url(avatar_url: str) -> None:
    # Other members' browsers load the avatar (movieinator A-P3-4).
    update = _create_update_me_schema(
        ("avatar_url", "locale", "email"), frozenset({"avatar_url", "email"})
    )
    register = _build_register_schema(["avatar_url"], invite_required=False)

    with pytest.raises(ValidationError):
        update(avatar_url=avatar_url)
    with pytest.raises(ValidationError):
        register(username="jordan", password="secret-pw", avatar_url=avatar_url)


@pytest.mark.parametrize(
    "avatar_url", ["https://avatars.example/me.png?s=64", "", None]
)
def test_profile_avatar_accepts_https_or_clearing(avatar_url: str | None) -> None:
    update = _create_update_me_schema(
        ("avatar_url", "locale", "email"), frozenset({"avatar_url", "email"})
    )
    register = _build_register_schema(["avatar_url"], invite_required=False)
    # A blank avatar clears it: no avatar is null, not "".
    stored = avatar_url or None

    assert update(avatar_url=avatar_url).avatar_url == stored
    assert (
        register(
            username="jordan", password="secret-pw", avatar_url=avatar_url
        ).avatar_url
        == stored
    )
