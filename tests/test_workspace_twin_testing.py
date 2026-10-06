"""The twin-tenant helpers, on an application that can be told to leak.

The application keeps notes per workspace; ``X-Workspace`` selects the
caller's. Each ``leak`` removes one workspace filter, the way a refactoring
would, and the helpers must notice exactly that.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
import pytest_asyncio
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import PlainTextResponse
from sqlalchemy import Column, Integer, MetaData, String, Table, delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from inator_backend_kit.workspace_testing import (
    ProbeClient,
    ProbeRequest,
    asgi_probe_client,
)
from inator_backend_kit.workspace_twin_testing import (
    TwinTenants,
    foreign_request_problems,
    read_snapshot,
    seed_twin_tenants,
    snapshot_differences,
    workspace_row_snapshot,
)

metadata = MetaData()
notes = Table(
    "notes",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("workspace_id", Integer, nullable=False),
    Column("title", String, nullable=False),
)
tags = Table(
    "tags",
    metadata,
    Column("workspace_id", Integer, primary_key=True),
    Column("name", String, primary_key=True),
)
# No primary key: its rows are ordered by all their columns.
visits = Table(
    "visits",
    metadata,
    Column("workspace_id", Integer, nullable=False),
    Column("page", String, nullable=False),
)
# No workspace column: never part of a workspace's rows.
settings = Table("settings", metadata, Column("key", String, primary_key=True))


def _application(engine: AsyncEngine, leak: str | None) -> FastAPI:
    app = FastAPI()

    def owned(workspace: int, route: str):
        # The filter a refactoring would lose.
        return notes.c.id.is_not(None) if leak == route else notes.c.workspace_id == workspace

    @app.post("/notes")
    async def create(body: dict, x_workspace: int = Header()) -> dict:
        async with engine.begin() as connection:
            created = await connection.execute(
                notes.insert().values(workspace_id=x_workspace, title=body["title"])
            )
            for name in body.get("tags", []):
                await connection.execute(
                    tags.insert().values(workspace_id=x_workspace, name=name)
                )
        return {"id": created.inserted_primary_key[0]}

    @app.get("/notes")
    async def listed(x_workspace: int = Header()) -> list[dict]:
        async with engine.connect() as connection:
            rows = await connection.execute(
                select(notes.c.id, notes.c.title)
                .where(owned(x_workspace, "list"))
                .order_by(notes.c.id)
            )
            return [dict(row) for row in rows.mappings()]

    @app.get("/notes/export", response_class=PlainTextResponse)
    async def export(x_workspace: int = Header()) -> str:
        async with engine.connect() as connection:
            rows = await connection.execute(
                select(notes.c.title).where(notes.c.workspace_id == x_workspace)
            )
            return "\n".join(row.title for row in rows)

    @app.post("/notes/search")
    async def search(body: dict, x_workspace: int = Header()) -> dict:
        async with engine.connect() as connection:
            rows = await connection.execute(
                select(notes.c.id).where(
                    notes.c.title.contains(body["text"]), notes.c.workspace_id == x_workspace
                )
            )
            return {"ids": [row.id for row in rows]}

    @app.get("/notes/by-title/{title}")
    async def by_title(title: str, x_workspace: int = Header()) -> dict:
        async with engine.connect() as connection:
            rows = await connection.execute(
                select(notes.c.id).where(notes.c.title == title, owned(x_workspace, "by-title"))
            )
            return {"ids": [row.id for row in rows]}

    @app.delete("/notes/{note_id}")
    async def remove(note_id: int, x_workspace: int = Header()) -> dict:
        async with engine.begin() as connection:
            removed = await connection.execute(
                delete(notes).where(notes.c.id == note_id, owned(x_workspace, "delete"))
            )
        if removed.rowcount == 0:
            raise HTTPException(404, "Note not found")
        return {"ok": True}

    @app.patch("/notes/{note_id}")
    async def rename(note_id: int, body: dict, x_workspace: int = Header()) -> dict:
        async with engine.begin() as connection:
            await connection.execute(
                update(notes)
                .where(notes.c.id == note_id, owned(x_workspace, "rename"))
                .values(title=body["title"])
            )
            mine = await connection.scalar(
                select(notes.c.id).where(
                    notes.c.id == note_id, notes.c.workspace_id == x_workspace
                )
            )
        # With the leak the neighbour's note is already renamed by now.
        if mine is None:
            raise HTTPException(404, "Note not found")
        return {"ok": True}

    return app


@dataclass(frozen=True, slots=True)
class Tenant:
    workspace_id: int
    client: ProbeClient
    note: int


@dataclass(frozen=True, slots=True)
class World:
    engine: AsyncEngine
    app: FastAPI

    async def seed(self, name: str) -> Tenant:
        workspace_id = {"tenant-a": 1, "tenant-b": 2}[name]
        client = asgi_probe_client(self.app, headers={"X-Workspace": str(workspace_id)})
        # The same title and tag for every tenant: the keys collide.
        created = await client(
            ProbeRequest("POST", "/notes", json_body={"title": "shopping", "tags": ["home"]})
        )
        assert created.status == 200, created.text
        return Tenant(workspace_id, client, int(created.text.split(":")[1].rstrip("}")))

    async def rows_of(self, tenant: Tenant) -> dict:
        async with self.engine.connect() as connection:
            return await workspace_row_snapshot(connection, metadata, tenant.workspace_id)


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    created = create_async_engine("sqlite+aiosqlite://")
    async with created.begin() as connection:
        await connection.run_sync(metadata.create_all)
    try:
        yield created
    finally:
        await created.dispose()


def _world(engine: AsyncEngine, leak: str | None = None) -> World:
    return World(engine, _application(engine, leak))


_READS = ["/notes", "/notes/by-title/shopping"]


async def _reads_before_and_after_the_twin(world: World) -> list[str]:
    a = await world.seed("tenant-a")
    before = await read_snapshot(a.client, _READS)
    await world.seed("tenant-b")
    return snapshot_differences(before, await read_snapshot(a.client, _READS))


@pytest.mark.asyncio
async def test_one_factory_seeds_both_tenants_and_the_extra_rows_go_to_b(
    engine: AsyncEngine,
) -> None:
    world = _world(engine)
    extras: list[int] = []

    async def only_b(tenant: Tenant) -> None:
        extras.append(tenant.workspace_id)

    tenants = await seed_twin_tenants(world.seed, only_b=only_b)

    assert isinstance(tenants, TwinTenants)
    assert (tenants.a.workspace_id, tenants.b.workspace_id) == (1, 2)
    assert extras == [2]
    # Twins: the same rows apart from the ids and the owner.
    rows_a, rows_b = await world.rows_of(tenants.a), await world.rows_of(tenants.b)
    assert [row["title"] for row in rows_a["notes"]] == ["shopping"]
    assert [row["title"] for row in rows_b["notes"]] == ["shopping"]
    with pytest.raises(ValueError):
        await seed_twin_tenants(world.seed, names=("same", "same"))


@pytest.mark.asyncio
async def test_what_a_reads_stays_the_same_when_the_twin_arrives(
    engine: AsyncEngine,
) -> None:
    assert await _reads_before_and_after_the_twin(_world(engine)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("leak", "changed"),
    [("list", ["GET /notes"]), ("by-title", ["GET /notes/by-title/shopping"])],
)
async def test_a_read_that_lost_its_filter_shows_the_twin(
    engine: AsyncEngine,
    leak: str,
    changed: list[str],
) -> None:
    # With an empty neighbour, or one with other titles, both leaks would
    # answer exactly as before.
    assert await _reads_before_and_after_the_twin(_world(engine, leak)) == changed


@pytest.mark.asyncio
async def test_a_snapshot_of_refusals_is_not_a_snapshot(engine: AsyncEngine) -> None:
    world = _world(engine)
    a = await world.seed("tenant-a")

    assert await read_snapshot(
        a.client,
        ["/notes/export", ProbeRequest("GET", "/notes/by-title/shopping")],
    ) == {
        # An answer that is not JSON is kept as its text.
        "GET /notes/export": "shopping",
        "GET /notes/by-title/shopping": {"ids": [a.note]},
    }
    # Two reads of one path that differ in their body are two reads.
    searches = await read_snapshot(
        a.client,
        [
            ProbeRequest("POST", "/notes/search", json_body={"text": "shop"}),
            ProbeRequest("POST", "/notes/search", json_body={"text": "nothing"}),
        ],
    )
    assert searches == {
        'POST /notes/search {"text": "shop"}': {"ids": [a.note]},
        'POST /notes/search {"text": "nothing"}': {"ids": []},
    }
    with pytest.raises(AssertionError, match="GET /notes/9/missing answered 404"):
        await read_snapshot(a.client, ["/notes", "/notes/9/missing"])
    with pytest.raises(ValueError, match="listed twice"):
        await read_snapshot(a.client, ["/notes", "/notes"])


@pytest.mark.asyncio
async def test_the_row_snapshot_covers_every_workspace_table_and_no_other(
    engine: AsyncEngine,
) -> None:
    world = _world(engine)
    tenants = await seed_twin_tenants(world.seed)

    async with engine.begin() as connection:
        await connection.execute(
            visits.insert(),
            [
                {"workspace_id": 2, "page": "notes"},
                {"workspace_id": 1, "page": "home"},
                {"workspace_id": 2, "page": "home"},
            ],
        )

    rows = await world.rows_of(tenants.b)

    assert set(rows) == {"notes", "tags", "visits"}
    assert rows["visits"] == [
        {"workspace_id": 2, "page": "home"},
        {"workspace_id": 2, "page": "notes"},
    ]
    assert rows["notes"] == [
        {"id": tenants.b.note, "workspace_id": 2, "title": "shopping"}
    ]
    assert rows["tags"] == [{"workspace_id": 2, "name": "home"}]


@pytest.mark.asyncio
async def test_the_workspace_column_can_have_another_name(engine: AsyncEngine) -> None:
    world = _world(engine)
    tenants = await seed_twin_tenants(world.seed)

    async with engine.connect() as connection:
        rows = await workspace_row_snapshot(
            connection, metadata, tenants.a.note, workspace_field="id"
        )

    # Only ``notes`` has an ``id`` column.
    assert rows == {"notes": [{"id": tenants.a.note, "workspace_id": 1, "title": "shopping"}]}


def test_a_key_only_one_snapshot_has_counts_as_a_difference() -> None:
    assert snapshot_differences({"a": 1, "b": 2, "same": 0}, {"b": 3, "c": 4, "same": 0}) == [
        "a",
        "b",
        "c",
    ]


def _foreign_requests(tenants: TwinTenants[Tenant]) -> list[ProbeRequest]:
    return [
        ProbeRequest("PATCH", f"/notes/{tenants.b.note}", json_body={"title": "taken"}),
        ProbeRequest("DELETE", f"/notes/{tenants.b.note}"),
    ]


@pytest.mark.asyncio
async def test_requests_for_the_twins_rows_are_refused_and_change_nothing(
    engine: AsyncEngine,
) -> None:
    world = _world(engine)
    tenants = await seed_twin_tenants(world.seed)

    problems = await foreign_request_problems(
        tenants.a.client,
        _foreign_requests(tenants),
        rows_of_neighbour=lambda: world.rows_of(tenants.b),
    )

    assert problems == []


@pytest.mark.asyncio
async def test_a_write_that_lost_its_filter_is_reported_with_what_it_changed(
    engine: AsyncEngine,
) -> None:
    world = _world(engine, "delete")
    tenants = await seed_twin_tenants(world.seed)

    problems = await foreign_request_problems(
        tenants.a.client,
        _foreign_requests(tenants),
        rows_of_neighbour=lambda: world.rows_of(tenants.b),
    )

    delete_note = f"DELETE /notes/{tenants.b.note}"
    assert problems == [
        f"{delete_note} answered 200, expected 404",
        f"{delete_note} changed the neighbour's notes",
    ]


@pytest.mark.asyncio
async def test_a_refusal_that_wrote_first_is_still_a_problem(
    engine: AsyncEngine,
) -> None:
    # The status alone looks right: 404. Only the neighbour's rows tell.
    world = _world(engine, "rename")
    tenants = await seed_twin_tenants(world.seed)

    problems = await foreign_request_problems(
        tenants.a.client,
        _foreign_requests(tenants),
        rows_of_neighbour=lambda: world.rows_of(tenants.b),
    )

    assert problems == [f"PATCH /notes/{tenants.b.note} changed the neighbour's notes"]


@pytest.mark.asyncio
async def test_a_neighbour_without_rows_cannot_show_that_nothing_changed(
    engine: AsyncEngine,
) -> None:
    # The snapshot reads a workspace that holds nothing (a wrong id here):
    # empty before and empty after would pass the leaking rename.
    world = _world(engine, "rename")
    tenants = await seed_twin_tenants(world.seed)

    async def rows_of_nobody() -> dict:
        async with engine.connect() as connection:
            return await workspace_row_snapshot(connection, metadata, 999)

    with pytest.raises(ValueError, match="holds no rows"):
        await foreign_request_problems(
            tenants.a.client,
            _foreign_requests(tenants),
            rows_of_neighbour=rows_of_nobody,
        )


@pytest.mark.asyncio
async def test_an_application_names_its_own_refusal_for_a_foreign_id(
    engine: AsyncEngine,
) -> None:
    world = _world(engine)
    tenants = await seed_twin_tenants(world.seed)

    problems = await foreign_request_problems(
        tenants.a.client,
        _foreign_requests(tenants)[1:],
        rows_of_neighbour=lambda: world.rows_of(tenants.b),
        refusals=(403, 410),
    )

    assert problems == [f"DELETE /notes/{tenants.b.note} answered 404, expected 403 or 410"]
