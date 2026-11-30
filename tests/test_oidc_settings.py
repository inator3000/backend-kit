"""Single sign-on is configured from the environment only."""

from __future__ import annotations

import pytest

from inator_backend_kit.oidc import ProviderSettings, oidc_config_from_env, sso_settings_from_env

ISSUER = "https://auth.example.org/application/o/thinginator/"


def test_nothing_set_means_no_sso_and_passwords_on():
    settings = sso_settings_from_env({})
    assert settings.provider is None
    assert (settings.client_secret, settings.registration, settings.password_login) == (
        None, False, True,
    )


def test_issuer_and_client_id_enable_sso_with_the_button_label():
    settings = sso_settings_from_env(
        {
            "OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": "thing", "OIDC_CLIENT_SECRET": " s3cret ",
            "OIDC_BUTTON_LABEL": "Authentik",
        }
    )
    provider = settings.provider
    assert (provider.issuer, provider.client_id, provider.label, provider.enabled) == (
        ISSUER, "thing", "Authentik", True,
    )
    assert settings.client_secret == "s3cret"


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"OIDC_ENABLED": "off"}, (False, False, True)),
        ({"OIDC_AUTO_REGISTER": "on"}, (True, True, True)),
        ({"PASSWORD_LOGIN": "0"}, (True, False, False)),
    ],
)
def test_the_switches(env, expected):
    settings = sso_settings_from_env({"OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": "thing", **env})
    assert (settings.provider.enabled, settings.registration, settings.password_login) == expected


@pytest.mark.parametrize(
    ("env", "named"),
    [
        ({"OIDC_ISSUER": ISSUER}, "OIDC_CLIENT_ID"),
        ({"OIDC_CLIENT_ID": "thing"}, "OIDC_ISSUER"),
        ({"OIDC_ISSUER": "http://auth.example.org/", "OIDC_CLIENT_ID": "t"}, "OIDC_ISSUER"),
        ({"OIDC_ISSUER": ISSUER + "?x=1", "OIDC_CLIENT_ID": "t"}, "OIDC_ISSUER"),
        ({"OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": "t", "OIDC_ENABLED": "maybe"}, "OIDC_ENABLED"),
        ({"PASSWORD_LOGIN": "disabled-ish"}, "PASSWORD_LOGIN"),
        ({"OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": "t", "OIDC_BUTTON_LABEL": "x" * 65}, "OIDC_BUTTON_LABEL"),
    ],
)
def test_a_setting_that_cannot_be_used_stops_startup_naming_it(env, named):
    with pytest.raises(ValueError, match=named):
        sso_settings_from_env(env)


def test_the_config_comes_from_the_process_environment(monkeypatch):
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "thing")
    monkeypatch.setenv("OIDC_AUTO_REGISTER", "yes")
    monkeypatch.delenv("OIDC_CLIENT_SECRET", raising=False)
    config = oidc_config_from_env(object)
    assert config.provider.issuer == ISSUER
    assert (config.client_secret, config.registration, config.password_login) == (None, True, True)


@pytest.mark.parametrize("slug", ["", "SSO", "a/b", "x\x00y", "-sso", "s" * 33])
def test_a_slug_no_route_or_cookie_path_can_carry_stops_startup(slug):
    with pytest.raises(ValueError, match="slug="):
        sso_settings_from_env({"OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": "thing"}, slug=slug)
    # A provider made directly (oidc_config_from_env's provider= override) too.
    with pytest.raises(ValueError, match="slug="):
        ProviderSettings(slug=slug, label="SSO", issuer=ISSUER, client_id="thing")


@pytest.mark.parametrize("slug", ["sso", "authentik", "corp_sso-2", "s" * 32])
def test_a_plain_slug_is_kept(slug):
    settings = sso_settings_from_env({"OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": "thing"}, slug=slug)
    assert settings.provider.slug == slug


def test_it_is_on_unless_the_environment_switches_it_off(monkeypatch):
    base = {"OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": "thing"}
    assert sso_settings_from_env(base).logout_at_provider is True
    assert sso_settings_from_env({**base, "OIDC_LOGOUT_AT_PROVIDER": "off"}).logout_at_provider is False
    with pytest.raises(ValueError, match="OIDC_LOGOUT_AT_PROVIDER"):
        sso_settings_from_env({**base, "OIDC_LOGOUT_AT_PROVIDER": "sometimes"})
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "thing")
    monkeypatch.setenv("OIDC_LOGOUT_AT_PROVIDER", "no")
    assert oidc_config_from_env(object).logout_at_provider is False


def test_email_sync_is_off_unless_the_environment_switches_it_on(monkeypatch):
    base = {"OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": "thing"}
    assert sso_settings_from_env(base).sync_email is False
    assert sso_settings_from_env({**base, "OIDC_SYNC_EMAIL": "on"}).sync_email is True
    with pytest.raises(ValueError, match="OIDC_SYNC_EMAIL"):
        sso_settings_from_env({**base, "OIDC_SYNC_EMAIL": "verified"})
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "thing")
    monkeypatch.setenv("OIDC_SYNC_EMAIL", "yes")
    assert oidc_config_from_env(object).sync_email is True


def test_groups_are_not_managed_unless_named():
    settings = sso_settings_from_env({"OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": "thing"})
    assert (settings.groups_claim, settings.admin_groups, settings.allowed_groups) == (
        "groups", None, None,
    )
    assert sso_settings_from_env({"OIDC_ADMIN_GROUPS": " , "}).admin_groups is None


def test_group_lists_are_comma_separated_names(monkeypatch):
    settings = sso_settings_from_env(
        {
            "OIDC_ADMIN_GROUPS": "inator-admins, authentik Admins ,",
            "OIDC_ALLOWED_GROUPS": "family",
            "OIDC_GROUPS_CLAIM": "roles",
        }
    )
    assert settings.admin_groups == frozenset({"inator-admins", "authentik Admins"})
    assert settings.allowed_groups == frozenset({"family"})
    assert settings.groups_claim == "roles"
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "thing")
    monkeypatch.setenv("OIDC_ALLOWED_GROUPS", "a,b")
    assert oidc_config_from_env(object).allowed_groups == frozenset({"a", "b"})


@pytest.mark.parametrize(
    ("env", "named"),
    [
        ({"OIDC_GROUPS_CLAIM": "a claim"}, "OIDC_GROUPS_CLAIM"),
        ({"OIDC_ADMIN_GROUPS": "x" * 256}, "OIDC_ADMIN_GROUPS"),
    ],
)
def test_a_groups_setting_that_cannot_be_used_stops_startup_naming_it(env, named):
    with pytest.raises(ValueError, match=named):
        sso_settings_from_env(env)
