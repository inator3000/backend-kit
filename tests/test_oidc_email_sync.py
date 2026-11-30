"""With ``OIDC_SYNC_EMAIL=on``, single sign-on keeps the account's email in
step with the provider's verified one, never taking another account's."""

from __future__ import annotations

import logging

import pytest
from sqlalchemy.exc import OperationalError

from inator_backend_kit.oidc.sql import SQLOidcAccounts

from _oidc_deploy import (
    deploy,
    first_admin,
    invited,
    landing,
    link,
    refreshed_user,
    sso_round_trip,
)

pytestmark = pytest.mark.asyncio


async def _ready(tmp_path, *, email="misaka@old.example", **options):
    """An admin with ``email`` who linked ``misaka-sub``."""

    sso = await deploy(tmp_path, **options)
    async with sso.client() as http:
        admin = await first_admin(http)
        if email is not None:
            changed = await http.patch("/api/auth/me", json={"email": email}, headers=admin)
            assert changed.status_code == 200, changed.text
        assert (await link(http, admin, sso.idp, subject="misaka-sub")).status_code == 303
    return sso, admin


async def _sign_in(sso, **identity):
    async with sso.client() as browser:
        done = await sso_round_trip(browser, sso.idp, subject="misaka-sub", **identity)
        assert landing(done)[0] == "/"
        return await refreshed_user(browser)


async def test_a_verified_email_from_the_provider_becomes_the_accounts(tmp_path):
    sso, _ = await _ready(tmp_path, sync_email=True)
    me = await _sign_in(sso, email="misaka@new.example", email_verified=True)
    assert me["email"] == "misaka@new.example"


async def test_an_account_without_an_email_gets_the_providers(tmp_path):
    sso, _ = await _ready(tmp_path, email=None, sync_email=True)
    assert (await _sign_in(sso, email="misaka@new.example"))["email"] == "misaka@new.example"


async def test_it_is_off_unless_switched_on(tmp_path):
    sso, _ = await _ready(tmp_path)
    assert (await _sign_in(sso, email="misaka@new.example"))["email"] == "misaka@old.example"


async def test_an_address_the_provider_does_not_vouch_for_changes_nothing(tmp_path):
    sso, _ = await _ready(tmp_path, sync_email=True)
    me = await _sign_in(sso, email="misaka@new.example", email_verified=False)
    assert me["email"] == "misaka@old.example"


async def test_no_email_from_the_provider_keeps_the_accounts(tmp_path):
    sso, _ = await _ready(tmp_path, sync_email=True)
    assert (await _sign_in(sso, email=None))["email"] == "misaka@old.example"


async def test_another_accounts_address_is_never_taken_and_the_sign_in_goes_on(tmp_path, caplog):
    sso, admin = await _ready(tmp_path, sync_email=True)
    other = await invited(sso, admin, "kuroko")
    async with sso.client() as http:
        taken = await http.patch("/api/auth/me", json={"email": "kuroko@example.org"}, headers=other)
        assert taken.status_code == 200, taken.text
    with caplog.at_level(logging.WARNING, logger="inator_backend_kit.oidc.service"):
        me = await _sign_in(sso, email="Kuroko@Example.org")
    assert me["email"] == "misaka@old.example"
    assert any("another account's" in record.getMessage() for record in caplog.records)
    assert not any("Kuroko@Example.org" in record.getMessage() for record in caplog.records)


async def test_the_same_address_in_another_letter_case_is_left_as_the_account_has_it(tmp_path):
    sso, _ = await _ready(tmp_path, sync_email=True)
    assert (await _sign_in(sso, email="MISAKA@old.example"))["email"] == "misaka@old.example"


async def test_an_address_too_long_to_store_keeps_the_accounts(tmp_path):
    sso, _ = await _ready(tmp_path, sync_email=True)
    long_address = "m" * 244 + "@example.org"
    assert len(long_address) == 256
    assert (await _sign_in(sso, email=long_address))["email"] == "misaka@old.example"


async def test_an_address_taken_meanwhile_keeps_the_accounts_and_the_sign_in_goes_on(
    tmp_path, monkeypatch, caplog
):
    sso, admin = await _ready(tmp_path, sync_email=True)
    other = await invited(sso, admin, "kuroko")
    async with sso.client() as http:
        taken = await http.patch("/api/auth/me", json={"email": "kuroko@example.org"}, headers=other)
        assert taken.status_code == 200, taken.text

    # The check saw the address free; another account took it before the write.
    async def free(self, email):
        return False

    monkeypatch.setattr(SQLOidcAccounts, "email_taken", free)
    with caplog.at_level(logging.WARNING):
        assert (await _sign_in(sso, email="kuroko@example.org"))["email"] == "misaka@old.example"
    # The log says why, as when the check itself sees the address taken.
    assert any("taken meanwhile" in r.getMessage() for r in caplog.records)


async def test_a_database_failure_while_copying_the_email_does_not_fail_the_sign_in(
    tmp_path, monkeypatch
):
    sso, _ = await _ready(tmp_path, sync_email=True)

    async def down(self, email):
        raise OperationalError("SELECT", {}, Exception("statement timeout"))

    monkeypatch.setattr(SQLOidcAccounts, "email_taken", down)
    assert (await _sign_in(sso, email="misaka@new.example"))["email"] == "misaka@old.example"
