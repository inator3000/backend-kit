"""Leaks the cross-workspace probe runner must not call clean.

Each app below hands workspace A something of workspace B's. A runner set up
the way a consumer would set it up has to fail ``assert_clean`` for each.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from inator_backend_kit.workspace_testing import (
    CrossWorkspaceProbeReport,
    asgi_probe_client,
    run_cross_workspace_probes,
)


class Order(BaseModel):
    item_ids: list[str]


class Bulk(BaseModel):
    ids: list[str]


def make_app(*, check_order_items: bool = False) -> FastAPI:
    items = {"ia": ("A", "A note"), "ib": ("B", "B secret note")}
    lists = {"la": "A", "lb": "B"}
    notes = {"na": "A", "nb": "B", "12": "B"}
    app = FastAPI()

    @app.get("/items")
    def list_items(x_workspace: str = Header()) -> dict[str, Any]:
        return {"items": [t for ws, t in items.values() if ws == x_workspace]}

    @app.get("/items/{item_id}")
    def get_item(item_id: str, x_workspace: str = Header()) -> dict[str, str]:
        if item_id not in items or items[item_id][0] != x_workspace:
            raise HTTPException(404, "not found")
        return {"title": items[item_id][1]}

    @app.get("/lists/{list_id}")
    def get_list(list_id: str, x_workspace: str = Header()) -> dict[str, str]:
        if lists.get(list_id) != x_workspace:
            raise HTTPException(404, "not found")
        return {"id": list_id}

    @app.put("/lists/{list_id}/order")
    def order(list_id: str, body: Order, x_workspace: str = Header()) -> dict[str, Any]:
        if lists.get(list_id) != x_workspace:
            raise HTTPException(404, "not found")
        if check_order_items and any(
            items.get(i, ("",))[0] != x_workspace for i in body.item_ids
        ):
            raise HTTPException(404, "not found")
        return {"order": [items[i][1] for i in body.item_ids if i in items]}

    @app.post("/items/bulk-delete")
    def bulk_delete(body: Bulk) -> dict[str, int]:
        for item_id in body.ids:
            items.pop(item_id, None)
        return {"deleted": len(body.ids)}

    @app.get("/notes")
    def list_notes(x_workspace: str = Header()) -> dict[str, Any]:
        own = [note for note, ws in notes.items() if ws == x_workspace]
        # Free text with a number word in it: "2" there is not a note id.
        return {"ids": own, "summary": f"{x_workspace} has notes 2 and more"}

    @app.delete("/notes/{note_id}", status_code=204)
    def delete_note(note_id: str, x_workspace: str = Header()) -> None:
        if notes.get(note_id) != x_workspace:
            raise HTTPException(404, "not found")
        notes.pop(note_id)

    return app


FOREIGN = {"item_id": "ib", "list_id": "lb", "note_id": "nb"}
OWN = {"item_id": "ia", "list_id": "la", "note_id": "na"}
BULK = {"POST /items/bulk-delete": "covered by test_bulk_delete"}


def _probe(app: FastAPI, **overrides: Any) -> CrossWorkspaceProbeReport:
    kwargs: dict[str, Any] = {
        "client_a": asgi_probe_client(app, headers={"X-Workspace": "A"}),
        "client_b": asgi_probe_client(app, headers={"X-Workspace": "B"}),
        "foreign_ids": FOREIGN,
        "own_ids": OWN,
        "foreign_markers": ["B secret note"],
        "bodies": {
            "PUT /lists/{list_id}/order": lambda ids: {"item_ids": [ids["item_id"]]}
        },
        "excluded": BULK,
    }
    kwargs.update(overrides)
    return asyncio.run(run_cross_workspace_probes(app.openapi(), **kwargs))


def _refused(report: CrossWorkspaceProbeReport, *words: str) -> None:
    with pytest.raises(AssertionError) as raised:
        report.assert_clean()
    lines = [line for line in str(raised.value).splitlines() if all(w in line for w in words)]
    assert lines, str(raised.value)


def test_the_set_up_used_below_is_clean_on_an_isolated_app() -> None:
    _probe(make_app(check_order_items=True)).assert_clean()


def test_a_list_of_ids_that_carries_none_of_b_is_refused() -> None:
    # The route checks the list but not the items; a body that sends an
    # empty list never offers it one of B's.
    report = _probe(
        make_app(),
        bodies={"PUT /lists/{list_id}/order": {"item_ids": []}},
    )

    _refused(report, "PUT /lists/{list_id}/order", "item_id")


def test_a_list_of_ids_that_carries_b_finds_the_leak() -> None:
    _refused(_probe(make_app()), "PUT /lists/{list_id}/order", "B secret note")


def test_a_bare_ids_field_is_an_id_field() -> None:
    report = _probe(make_app(check_order_items=True), excluded={})

    _refused(report, "POST /items/bulk-delete", "ids")


def test_a_write_the_runner_sent_nothing_fails_assert_clean() -> None:
    # Named in shared_values, `ids` no longer makes the route a problem; it
    # still takes no id the runner knows of, so it is unprobed.
    report = _probe(
        make_app(check_order_items=True),
        excluded={},
        shared_values={"ids": "-"},
    )

    assert report.unprobed == ("POST /items/bulk-delete",)
    _refused(report, "POST /items/bulk-delete", "unprobed")


def test_an_unprobed_write_excluded_with_a_reason_is_clean() -> None:
    report = _probe(make_app(check_order_items=True), shared_values={"ids": "-"})

    report.assert_clean()
    assert report.unprobed == ()


def test_a_foreign_id_that_b_never_reads_is_refused() -> None:
    # A stale id of B's note: A's DELETE and the never-existing id both get
    # 404, so the comparison would pass without having tested anything.
    report = _probe(
        make_app(check_order_items=True),
        foreign_ids={**FOREIGN, "note_id": "nb-stale"},
    )

    _refused(report, "note_id", "nb-stale")


@pytest.mark.parametrize("never", ["2", "b"])
def test_a_never_existing_id_inside_one_b_lists_is_refused(never: str) -> None:
    # B lists notes "nb" and "12": "b" and "2" are inside them (and "2" in
    # every date) but name nothing, so they count as unseen.
    report = _probe(make_app(check_order_items=True), foreign_ids={**FOREIGN, "note_id": never})

    _refused(report, "note_id", repr(never))


def test_a_foreign_id_b_lists_is_accepted_without_a_read_by_it() -> None:
    # The notes route has no GET by id; B's list names "nb".
    report = _probe(make_app(check_order_items=True))

    report.assert_clean()
    assert "DELETE /notes/{note_id}" in report.probed
