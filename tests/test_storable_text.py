"""The kit's own text fields refuse what a database cannot store, by name.

PostgreSQL refuses NUL in a text column and asyncpg cannot encode a lone
surrogate half, so without the character policy a NUL reached the database
and came back as a 500 there (SQLite stored it). The policy answers 422 with
the field's ``loc`` on every database instead. (Pydantic itself refuses a
lone surrogate in a JSON string, ``string_unicode``.) These cases run on
SQLite here; ``test_storable_text_postgres.py`` runs them on PostgreSQL.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import String, Text, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    SecurityConfig,
    StrictRequestModel,
    bounded_string,
    create_auth_bundle,
    create_backend_dependencies,
)
from test_password_change import (
    ORIGIN,
    PASSWORD,
    PASSWORD_HASH,
    ApiToken,
    Base,
    BrowserSession,
    Invite,
    User,
    browser_session_config,
    sign_in,
)

SECRET = "test-secret-that-is-at-least-32-bytes-long"

# (method, path, body, the refused field's loc, the error type)
REFUSED = [
    (
        "patch",
        "/auth/me",
        {"email": "a\x00@example.test"},
        ["body", "email"],
        "text_unstorable",
    ),
    ("patch", "/auth/me", {"locale": "u\x00k"}, ["body", "locale"], "text_unstorable"),
    (
        "patch",
        "/auth/me",
        {"locale": "u\nk"},
        ["body", "locale"],
        "text_not_single_line",
    ),
    (
        "patch",
        "/auth/me",
        {"email": "a\t@example.test"},
        ["body", "email"],
        "text_not_single_line",
    ),
    (
        "post",
        "/tokens",
        {"name": "cli\x00", "currentPassword": PASSWORD},
        ["body", "name"],
        "text_unstorable",
    ),
    (
        "post",
        "/tokens",
        {"name": "cli\r\nnext", "currentPassword": PASSWORD},
        ["body", "name"],
        "text_not_single_line",
    ),
    ("post", "/invites", {"note": "for\x00rei"}, ["body", "note"], "text_unstorable"),
    (
        "post",
        "/invites",
        {"note": "for\x7frei"},
        ["body", "note"],
        "text_not_single_line",
    ),
    # Anonymous: the username and the invite code are looked up as given.
    (
        "post",
        "/auth/login",
        {"username": "asu\x00ka", "password": PASSWORD},
        ["body", "username"],
        "text_unstorable",
    ),
    (
        "post",
        "/auth/register",
        {
            "username": "neo",
            "password": "correct horse battery",
            "invite_code": "x\x00y",
        },
        ["body", "invite_code"],
        "text_unstorable",
    ),
]


@dataclass(frozen=True)
class TextDeployment:
    app: FastAPI
    engine: AsyncEngine
    sessions: async_sessionmaker


async def deploy_text_routes(url: str, **engine_options: Any) -> TextDeployment:
    """The kit's auth, token and invite routes on the database at ``url``."""

    engine = create_async_engine(url, **engine_options)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    dependencies = create_backend_dependencies(
        user_model=User,
        token_model=ApiToken,
        session_factory=sessions,
        security=SecurityConfig(secret=SECRET),
        browser_session_model=BrowserSession,
    )
    bundle = create_auth_bundle(
        user_model=User,
        invite_model=Invite,
        token_model=ApiToken,
        dependencies=dependencies,
        token_prefix="test_",
        browser_session=browser_session_config(),
    )
    app = FastAPI()
    app.include_router(bundle.auth_router)
    app.include_router(bundle.tokens_router)
    app.include_router(bundle.invites_router)
    async with sessions() as db:
        db.add(User(username="asuka", password_hash=PASSWORD_HASH))
        await db.commit()
    return TextDeployment(app=app, engine=engine, sessions=sessions)


def client(deployment: TextDeployment) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=deployment.app),
        base_url="https://api.test",
        headers={"Origin": ORIGIN},
    )


async def assert_refusals_name_the_field(deployment: TextDeployment) -> None:
    async with client(deployment) as tab:
        headers = {"Authorization": f"Bearer {await sign_in(tab)}"}
        for method, path, body, loc, error_type in REFUSED:
            response = await tab.request(method, path, json=body, headers=headers)
            assert response.status_code == 422, (path, body, response.text)
            errors = response.json()["detail"]
            assert [error["loc"] for error in errors] == [loc], (path, body)
            assert errors[0]["type"] == error_type, (path, body)
    async with deployment.sessions() as db:
        user = (await db.execute(select(User))).scalar_one()
        assert (user.email, user.locale) == (None, "en-US")


async def assert_unstorable_lookups_answer_not_found(
    deployment: TextDeployment,
) -> None:
    """A code in the path is looked up as given: a NUL there is a code no one
    has, never a database error."""

    async with client(deployment) as tab:
        headers = {"Authorization": f"Bearer {await sign_in(tab)}"}
        unknown = await tab.delete("/invites/WI-ABCD-EFGH-JKLM", headers=headers)
        with_nul = await tab.delete("/invites/WI-AB%00CD", headers=headers)
    assert (unknown.status_code, with_nul.status_code) == (404, 404), with_nul.text
    assert with_nul.json() == unknown.json()


async def assert_single_line_text_is_stored(deployment: TextDeployment) -> None:
    async with client(deployment) as tab:
        headers = {"Authorization": f"Bearer {await sign_in(tab)}"}
        profile = await tab.patch(
            "/auth/me",
            json={"locale": "uk", "email": "asuka@example.test"},
            headers=headers,
        )
        token = await tab.post(
            "/tokens",
            json={"name": "Ноутбук — CLI", "currentPassword": PASSWORD},
            headers=headers,
        )
        invite = await tab.post("/invites", json={"note": "Для Рей"}, headers=headers)
    assert profile.status_code == 200, profile.text
    assert token.status_code in (200, 201), token.text
    assert invite.status_code in (200, 201), invite.text
    async with deployment.sessions() as db:
        user = (await db.execute(select(User))).scalar_one()
        assert (user.email, user.locale) == ("asuka@example.test", "uk")
        assert (await db.execute(select(ApiToken.name))).scalar_one() == "Ноутбук — CLI"


@pytest_asyncio.fixture
async def sqlite_deployment(tmp_path: Path) -> AsyncIterator[TextDeployment]:
    deployment = await deploy_text_routes(
        f"sqlite+aiosqlite:///{tmp_path / 'text.db'}", connect_args={"timeout": 20}
    )
    try:
        yield deployment
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_kit_text_fields_refuse_unstorable_and_multi_line_text_by_name(
    sqlite_deployment: TextDeployment,
) -> None:
    await assert_refusals_name_the_field(sqlite_deployment)


@pytest.mark.asyncio
async def test_a_nul_in_a_looked_up_code_is_not_found(
    sqlite_deployment: TextDeployment,
) -> None:
    await assert_unstorable_lookups_answer_not_found(sqlite_deployment)


@pytest.mark.asyncio
async def test_kit_text_fields_still_store_ordinary_text(
    sqlite_deployment: TextDeployment,
) -> None:
    await assert_single_line_text_is_stored(sqlite_deployment)


class NotesBase(DeclarativeBase):
    pass


class Note(NotesBase):
    __tablename__ = "notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(80))
    body: Mapped[str] = mapped_column(Text)


class NoteIn(StrictRequestModel):
    title: Annotated[
        str,
        bounded_string(
            min_length=1, max_length=80, strip_whitespace=True, single_line=True
        ),
    ]
    body: Annotated[str, bounded_string(max_length=2000)]


MULTI_LINE_BODY = "First line\n\tindented second\r\nthird"


async def deploy_notes(url: str, **engine_options: Any) -> TextDeployment:
    """An application route storing an application's own bounded strings."""

    engine = create_async_engine(url, **engine_options)
    async with engine.begin() as connection:
        await connection.run_sync(NotesBase.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    app = FastAPI()

    @app.post("/notes", status_code=201)
    async def add_note(payload: NoteIn) -> dict[str, int]:
        async with sessions() as db:
            note = Note(title=payload.title, body=payload.body)
            db.add(note)
            await db.commit()
            return {"id": note.id}

    return TextDeployment(app=app, engine=engine, sessions=sessions)


async def assert_notes_keep_lines_and_refuse_the_rest(
    deployment: TextDeployment,
) -> None:
    refused = [
        ({"title": "Ok", "body": "a\x00b"}, ["body", "body"], "text_unstorable"),
        ({"title": "O\x00k", "body": ""}, ["body", "title"], "text_unstorable"),
        (
            {"title": "Two\nlines", "body": ""},
            ["body", "title"],
            "text_not_single_line",
        ),
        ({"title": "Tab\there", "body": ""}, ["body", "title"], "text_not_single_line"),
        ({"title": "Bell\x07", "body": ""}, ["body", "title"], "text_not_single_line"),
        (
            {"title": "Next\x85line", "body": ""},
            ["body", "title"],
            "text_not_single_line",
        ),
        (
            {"title": "Line\u2028sep", "body": ""},
            ["body", "title"],
            "text_not_single_line",
        ),
    ]
    async with client(deployment) as tab:
        for body, loc, error_type in refused:
            response = await tab.post("/notes", json=body)
            assert response.status_code == 422, (body, response.text)
            errors = response.json()["detail"]
            assert [(error["loc"], error["type"]) for error in errors] == [
                (loc, error_type)
            ], body
        # Surrounding whitespace is stripped before the check, so a trailing
        # newline from a pasted name is no refusal.
        kept = await tab.post(
            "/notes", json={"title": " Нотатка — №1\n", "body": MULTI_LINE_BODY}
        )
    assert kept.status_code == 201, kept.text
    async with deployment.sessions() as db:
        stored = (await db.execute(select(Note.title, Note.body))).one()
    assert tuple(stored) == ("Нотатка — №1", MULTI_LINE_BODY)


@pytest_asyncio.fixture
async def sqlite_notes(tmp_path: Path) -> AsyncIterator[TextDeployment]:
    deployment = await deploy_notes(f"sqlite+aiosqlite:///{tmp_path / 'notes.db'}")
    try:
        yield deployment
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_bounded_strings_keep_line_breaks_only_where_multi_line(
    sqlite_notes: TextDeployment,
) -> None:
    await assert_notes_keep_lines_and_refuse_the_rest(sqlite_notes)
