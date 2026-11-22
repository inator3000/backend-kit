from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import dataclass
from uuid import UUID

import pytest
from fastapi import FastAPI, Header
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from inator_backend_kit.context import OperationContext
from inator_backend_kit.search import (
    SearchConfig,
    SearchHit,
    SearchRegistry,
    SearchRequest,
    SearchResult,
    app_path_problem,
    create_search_router,
    title_score,
)
from inator_backend_kit.search_testing import search_isolation_problems

WS_A = UUID("00000000-0000-4000-8000-0000000000a1")
WS_B = UUID("00000000-0000-4000-8000-0000000000b2")


def _database(tmp_path) -> str:
    path = tmp_path / "search.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "create table notes (id text primary key, workspace_id text, title text)"
        )
        for workspace, prefix in ((WS_A, "a"), (WS_B, "b")):
            for number, title in enumerate(["Rack 2", "SSD 1TB", "Spare SSD"]):
                connection.execute(
                    "insert into notes values (?, ?, ?)",
                    (f"{prefix}{number}", str(workspace), title),
                )
    return f"sqlite+aiosqlite:///{path}"


@dataclass
class Notes:
    """A provider over the notes table, filtered by the context's workspace
    unless ``leaky``."""

    key: str = "notes"
    label: str = "Notes"
    roles: frozenset[str] | None = None
    leaky: bool = False

    async def search(self, request: SearchRequest, *, context, db) -> SearchResult:
        where = "lower(title) like lower(:q)" + (
            "" if self.leaky else " and workspace_id = :ws"
        )
        rows = (
            await db.execute(
                text(f"select id, title from notes where {where} order by title"),
                {"q": f"%{request.text}%", "ws": str(context.workspace_id)},
            )
        ).all()
        hits = sorted(
            (
                SearchHit(
                    id=row.id,
                    title=row.title,
                    url=f"/notes/{row.id}",
                    score=title_score(request.text, row.title),
                )
                for row in rows
            ),
            key=lambda hit: -hit.score,
        )
        return SearchResult(
            hits=hits, total=len(rows), more_url=f"/notes?q={request.text}"
        )


@dataclass
class Broken:
    """A provider whose SQL fails, which on PostgreSQL aborts the transaction."""

    key: str = "broken"
    label: str = "Broken"
    roles: frozenset[str] | None = None

    async def search(self, request, *, context, db) -> SearchResult:
        await db.execute(text("select * from no_such_table"))
        return SearchResult()


@dataclass
class Fixed:
    key: str
    label: str = "Fixed"
    roles: frozenset[str] | None = None
    url: str = "/fixed"

    async def search(self, request, *, context, db) -> SearchResult:
        return SearchResult(hits=[SearchHit(id="1", title="Fixed", url=self.url)])


@dataclass
class OnlyFor:
    """A provider with a group only for texts that start with ``prefix``."""

    key: str = "only"
    label: str = "Only"
    roles: frozenset[str] | None = None
    prefix: str = "rack"

    async def search(self, request, *, context, db) -> SearchResult | None:
        if not request.text.startswith(self.prefix):
            return None
        return SearchResult()


def _client(tmp_path, providers, **config) -> TestClient:
    engine = create_async_engine(_database(tmp_path))
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def db():
        async with sessions() as session:
            async with session.begin():
                yield session

    def context(
        x_actor: str = Header(default="1"),
        x_workspace: str = Header(default=str(WS_A)),
        x_role: str = Header(default="viewer"),
    ) -> OperationContext:
        return OperationContext(
            actor_id=int(x_actor), workspace_id=UUID(x_workspace), role=x_role
        )

    app = FastAPI()
    app.include_router(
        create_search_router(
            SearchConfig(SearchRegistry(providers), context=context, db=db, **config)
        ),
        prefix="/api",
    )
    return TestClient(app)


def test_groups_follow_the_registry_order_and_hits_their_score(tmp_path) -> None:
    client = _client(tmp_path, [Fixed(key="first"), Notes()])

    body = client.get("/api/search", params={"q": "ssd"}).json()

    assert [group["key"] for group in body["groups"]] == ["first", "notes"]
    notes = body["groups"][1]
    # "SSD 1TB" starts with the text, "Spare SSD" has it as a word.
    assert [hit["title"] for hit in notes["hits"]] == ["SSD 1TB", "Spare SSD"]
    assert notes["total"] == 2
    assert notes["more_url"] == "/notes?q=ssd"
    assert notes["error"] is None


def test_a_workspace_never_sees_the_twin_workspaces_records(tmp_path) -> None:
    client = _client(tmp_path, [Notes()])

    a = client.get("/api/search", params={"q": "ssd"}).json()["groups"][0]
    b = client.get(
        "/api/search", params={"q": "ssd"}, headers={"X-Workspace": str(WS_B)}
    ).json()["groups"][0]

    assert {hit["id"] for hit in a["hits"]} == {"a1", "a2"}
    assert {hit["id"] for hit in b["hits"]} == {"b1", "b2"}


def test_a_provider_for_some_roles_is_left_out_silently_for_the_others(
    tmp_path,
) -> None:
    client = _client(
        tmp_path, [Fixed(key="admin", roles=frozenset({"owner"})), Notes()]
    )

    viewer = client.get("/api/search", params={"q": "rack"}).json()
    owner = client.get(
        "/api/search", params={"q": "rack"}, headers={"X-Role": "owner"}
    ).json()
    asked = client.get("/api/search", params={"q": "rack", "providers": "admin"}).json()

    assert [group["key"] for group in viewer["groups"]] == ["notes"]
    assert [group["key"] for group in owner["groups"]] == ["admin", "notes"]
    assert asked["groups"] == []


def test_providers_narrows_the_search_to_the_keys_named(tmp_path) -> None:
    client = _client(tmp_path, [Fixed(key="first"), Notes()])

    body = client.get(
        "/api/search", params={"q": "rack", "providers": "notes, unknown"}
    ).json()

    assert [group["key"] for group in body["groups"]] == ["notes"]


def test_a_provider_answering_none_has_no_group_for_that_text(tmp_path) -> None:
    client = _client(tmp_path, [Notes(), OnlyFor()])

    other = client.get("/api/search", params={"q": "ssd"}).json()
    its_own = client.get("/api/search", params={"q": "rack"}).json()

    assert [group["key"] for group in other["groups"]] == ["notes"]
    # Without hits the group is still there for a text it answers.
    assert [group["key"] for group in its_own["groups"]] == ["notes", "only"]
    assert its_own["groups"][1]["error"] is None


def test_a_failing_provider_answers_unavailable_and_the_next_still_reads(
    tmp_path,
) -> None:
    client = _client(tmp_path, [Broken(), Notes()])

    response = client.get("/api/search", params={"q": "rack"})

    assert response.status_code == 200
    broken, notes = response.json()["groups"]
    assert broken["error"] == "unavailable" and broken["hits"] == []
    assert [hit["title"] for hit in notes["hits"]] == ["Rack 2"]


@pytest.mark.parametrize(
    "url",
    [
        "//evil.example/x",
        "https://evil.example",
        "javascript:alert(1)",
        "/\\evil",
        "notes/1",
        "/a\nb",
    ],
)
def test_a_hit_leading_off_the_application_is_refused(tmp_path, url) -> None:
    assert app_path_problem(url) is not None
    with pytest.raises(ValueError):
        SearchHit(id="1", title="x", url=url)
    with pytest.raises(ValueError):
        SearchResult(more_url=url)
    client = _client(tmp_path, [Fixed(key="evil", url=url), Notes()])

    evil, notes = client.get("/api/search", params={"q": "rack"}).json()["groups"]

    assert evil["error"] == "unavailable" and evil["hits"] == []
    assert notes["hits"]


def test_app_paths_with_queries_and_colons_later_are_allowed() -> None:
    assert app_path_problem("/things?q=class:server ram>=64") is None


def test_each_actor_has_its_own_rate_budget(tmp_path) -> None:
    now = [1000.0]
    client = _client(tmp_path, [Notes()], rate_limit_per_minute=2, clock=lambda: now[0])

    statuses = [
        client.get("/api/search", params={"q": "rack"}).status_code for _ in range(3)
    ]
    other = client.get("/api/search", params={"q": "rack"}, headers={"X-Actor": "2"})
    refused = client.get("/api/search", params={"q": "rack"})

    assert statuses == [200, 200, 429]
    assert refused.headers["Retry-After"] == "60"
    assert other.status_code == 200


def test_providers_past_the_time_budget_answer_timeout(tmp_path) -> None:
    now = [0.0]

    @dataclass
    class Slow:
        key: str = "slow"
        label: str = "Slow"
        roles: frozenset[str] | None = None

        async def search(self, request, *, context, db) -> SearchResult:
            now[0] += 3
            return SearchResult()

    client = _client(
        tmp_path, [Slow(), Notes()], budget_seconds=2.0, clock=lambda: now[0]
    )

    slow, notes = client.get("/api/search", params={"q": "rack"}).json()["groups"]

    assert slow["error"] is None
    assert notes["error"] == "timeout" and notes["hits"] == []


def test_limit_caps_the_hits_per_group_and_the_text_is_bounded(tmp_path) -> None:
    client = _client(tmp_path, [Notes()])

    one = client.get("/api/search", params={"q": "s", "limit": 1}).json()["groups"][0]

    assert len(one["hits"]) == 1 and one["total"] == 2
    assert client.get("/api/search", params={"q": "x" * 201}).status_code == 422
    assert (
        client.get("/api/search", params={"q": "rack", "limit": 11}).status_code == 422
    )
    blank = client.get("/api/search", params={"q": "   "}).json()
    assert blank["groups"][0]["hits"] == []


def test_title_score_ranks_whole_then_start_then_word_then_inside() -> None:
    assert title_score("ssd", "SSD") == 1.0
    assert title_score("Ssd", "ssd 1tb") == 0.8
    assert title_score("ssd", "Spare SSD") == 0.6
    assert title_score("sd", "Spare SSD") == 0.4
    assert title_score("cafe", "Café") == 1.0
    assert title_score("ssd", "Rack 2") == 0.0
    assert title_score("ssd", "Rack 2", other_field=True) == 0.2


def test_registry_refuses_duplicate_and_malformed_keys() -> None:
    with pytest.raises(ValueError):
        SearchRegistry([Fixed(key="a"), Fixed(key="a")])
    with pytest.raises(ValueError):
        SearchRegistry([Fixed(key="Things")])


def test_isolation_helper_tells_a_leaky_provider_from_a_filtered_one(tmp_path) -> None:
    async def problems(provider, folder: str) -> list[str]:
        (tmp_path / folder).mkdir()
        engine = create_async_engine(_database(tmp_path / folder))
        async with async_sessionmaker(engine)() as db:
            return await search_isolation_problems(
                SearchRegistry([provider]),
                db=db,
                mine=OperationContext(actor_id=1, workspace_id=WS_A),
                theirs=OperationContext(actor_id=2, workspace_id=WS_B),
                texts=["ssd", "nothing-matches-this"],
            )

    filtered = asyncio.run(problems(Notes(), "filtered"))
    leaky = asyncio.run(problems(Notes(leaky=True), "leaky"))

    assert filtered == [
        "'nothing-matches-this': no provider found anything; seed records it matches"
    ]
    assert any(
        "returned 4 record(s) of both workspaces" in problem for problem in leaky
    )
