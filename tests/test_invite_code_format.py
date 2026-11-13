"""Invite codes as ``<APP>-XXXX-XXXX-XXXX``, typed loosely, stored as hashes."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text

from inator_backend_kit import (
    generate_invite_code,
    hash_invite_code,
    hash_plaintext_invite_codes,
    invite_code_key,
)

from _admin_deploy import (
    Base,
    Invite,
    client,
    deploy,
    first_admin,
    register,
    running,
    sqlite_url,
)

UNAMBIGUOUS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_RE = re.compile(rf"THING-[{UNAMBIGUOUS}]{{4}}-[{UNAMBIGUOUS}]{{4}}-[{UNAMBIGUOUS}]{{4}}")


def test_a_generated_code_is_the_prefix_and_twelve_unambiguous_letters() -> None:
    codes = {generate_invite_code("THING") for _ in range(200)}

    assert all(CODE_RE.fullmatch(code) for code in codes)
    # 60 bits: 200 draws never repeat.
    assert len(codes) == 200


@pytest.mark.parametrize(
    "typed",
    [
        "THING-7HX9-AS3K-M2QD",
        "thing-7hx9-as3k-m2qd",
        "7HX9-AS3K-M2QD",
        "7hx9as3km2qd",
        "  THING 7HX9 AS3K M2QD\n",
        "THING7HX9AS3KM2QD",
        # A code an older kit made for this app keeps its WI prefix.
        "WI-7HX9-AS3K-M2QD",
    ],
)
def test_every_spelling_of_a_code_has_the_same_hash(typed: str) -> None:
    assert hash_invite_code(typed, "THING") == hash_invite_code(
        "THING-7HX9-AS3K-M2QD", "THING"
    )


@pytest.mark.parametrize(
    "typed",
    [
        "ABCDEF-ABCD-EF23-4567",
        "ABCDEF234567",
        "abcd-ef23-4567",
        "abcdefabcdef234567",
    ],
)
def test_a_six_letter_prefix_does_not_eat_a_body_that_begins_with_it(
    typed: str,
) -> None:
    # The old six-letter body belongs to WI codes only; read under any
    # prefix, the prefixless spelling of this code lost half its letters.
    assert hash_invite_code(typed, "ABCDEF") == hash_invite_code(
        "ABCDEF-ABCD-EF23-4567", "ABCDEF"
    )


def test_an_old_six_letter_code_still_reads_with_and_without_wi() -> None:
    assert invite_code_key("WI-7HX9-AS", "THING") == invite_code_key("7hx9as", "THING")
    assert invite_code_key("THING-7HX9-AS", "THING").startswith("raw:")


def test_a_code_outside_the_kit_shape_stays_case_sensitive() -> None:
    assert invite_code_key("Mixed-Case_Bootstrap", "THING") != invite_code_key(
        "mixed-case_bootstrap", "THING"
    )


@pytest.mark.asyncio
async def test_the_table_holds_no_plaintext_and_the_list_shows_only_a_hint(
    tmp_path: Path,
) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployment), client(deployment.app) as http:
            admin = await first_admin(http)
            created = await http.post("/api/invites", json={"note": "Rei"}, headers=admin)
            listed = await http.get("/api/invites", headers=admin)

        assert created.status_code == 200, created.text
        code = created.json()["code"]
        assert CODE_RE.fullmatch(code)
        async with deployment.engine.connect() as connection:
            dump = "\n".join(
                str(tuple(row))
                for row in await connection.execute(text("SELECT * FROM invite_codes"))
            )
        body = code.split("-", 1)[1]
        for fragment in (code, body, body.replace("-", "")):
            assert fragment not in dump
        [row] = listed.json()
        assert row["code"] is None
        assert row["hint"] == code[-4:]
        assert row["id"] == created.json()["id"]
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_a_hashed_code_redeems_typed_in_lower_case_without_prefix(
    tmp_path: Path,
) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployment), client(deployment.app) as http:
            admin = await first_admin(http)
            code = (await http.post("/api/invites", json={}, headers=admin)).json()["code"]
            loose = code.removeprefix("THING-").replace("-", " ").lower()
            async with client(deployment.app, "203.0.113.20") as guest:
                redeemed = await register(guest, "rei", loose)
                again = await register(guest, "shinji", code)

        assert redeemed.status_code == 200, redeemed.text
        assert again.status_code == 400
        assert again.json()["detail"]["code"] == "invite_code_invalid"
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_an_invite_is_revoked_by_its_id(tmp_path: Path) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployment), client(deployment.app) as http:
            admin = await first_admin(http)
            created = (await http.post("/api/invites", json={}, headers=admin)).json()
            revoked = await http.delete(
                f"/api/invites/by-id/{created['id']}", headers=admin
            )
            async with client(deployment.app, "203.0.113.21") as guest:
                refused = await register(guest, "rei", created["code"])

        assert revoked.status_code == 200, revoked.text
        assert refused.status_code == 400
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "typed"),
    [
        ("WI-7HX9-AS3K-M2QD", "wi 7hx9 as3k m2qd"),
        ("WI-7HX9-AS", "WI-7HX9-AS"),
        # The mixed-case invite ensure_first_invite seeded.
        ("q3V_x-Bootstrap-Seed0", "q3V_x-Bootstrap-Seed0"),
    ],
)
async def test_codes_handed_out_before_the_migration_still_redeem(
    tmp_path: Path, stored: str, typed: str
) -> None:
    url = sqlite_url(tmp_path)
    sync = create_engine(url.replace("+aiosqlite", ""))
    Base.metadata.create_all(sync)
    with sync.begin() as connection:
        # The old table: the plaintext, no hint yet.
        connection.execute(
            text(
                "INSERT INTO invite_codes (id, code, created_at) "
                "VALUES (:id, :code, CURRENT_TIMESTAMP)"
            ),
            {"id": "0192f2c4a1b27c3d8e9f0a1b2c3d4e5f", "code": stored},
        )
        # A registered user exists (the invite's creator, say).
        connection.execute(
            text(
                "INSERT INTO users (id, username, password_hash, locale, is_admin, created_at) "
                "VALUES ('0192f2c4a1b27c3d8e9f0a1b2c3d4e60', 'misaka', 'x', 'en-US', 1, CURRENT_TIMESTAMP)"
            )
        )
        converted = hash_plaintext_invite_codes(connection, prefix="THING")
        again = hash_plaintext_invite_codes(connection, prefix="THING")
        stored_now = connection.execute(select(Invite.code)).scalar_one()
    sync.dispose()
    assert (converted, again) == (1, 0)
    assert stored not in stored_now

    deployment = await deploy(url, create_schema=False)
    try:
        async with running(deployment), client(deployment.app) as guest:
            response = await register(guest, "rei", typed)
        assert response.status_code == 200, response.text
    finally:
        await deployment.engine.dispose()
