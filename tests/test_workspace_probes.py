"""The cross-workspace probe runner finds the leaks an app can have.

The app under test is a small two-workspace FastAPI service whose handlers
can be switched to each kind of leak the runner exists to catch.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any, Literal

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from inator_backend_kit.workspace_testing import (
    BodyVariants,
    CrossWorkspaceProbeReport,
    RouteIds,
    ProbeRequest,
    asgi_probe_client,
    run_cross_workspace_probes,
)


FOREIGN_FOLDER_OWNER = {"fa": "A", "fa2": "A", "fb": "B"}


def _folders() -> dict[str, dict[str, str]]:
    return {
        "fa": {"workspace": "A", "name": "A inbox"},
        "fa2": {"workspace": "A", "name": "A archive"},
        "fb": {"workspace": "B", "name": "B secret folder"},
    }


def _items() -> dict[str, dict[str, str]]:
    return {
        "ia": {"workspace": "A", "folder": "fa", "title": "A note"},
        "ib": {"workspace": "B", "folder": "fb", "title": "B secret note"},
    }


class Rename(BaseModel):
    title: str


class NewItem(BaseModel):
    title: str
    folder_id: str


class Merge(BaseModel):
    target_folder_id: str


class NewFolder(BaseModel):
    name: str


class Link(BaseModel):
    # Valid shape depends on kind: a folder link names no item, and back.
    kind: Literal["folder", "item"]
    folder_id: str | None = None
    other_item_id: str | None = None


class Place(BaseModel):
    folder_id: str


class Note(BaseModel):
    text: str
    place: Place | None = None


class NoteBatch(BaseModel):
    places: list[Place]


class Pin(BaseModel):
    # One schema id and one free-form reference in the same body.
    folder_id: str
    ref: str


class Import(BaseModel):
    # A free-form reference: no `_id` field in the schema.
    ref: str
    count: int


class Shortcut(BaseModel):
    # Named like a folder, holds an item: the route's own meaning wins.
    folder_id: str


def make_app(*leaks: str) -> FastAPI:
    """``leaks`` names the handlers that ignore the caller's workspace."""

    items = _items()
    folders = _folders()
    app = FastAPI()

    def item_of(workspace: str, item_id: str, leak: str) -> dict[str, str]:
        item = items.get(item_id)
        if item is None:
            raise HTTPException(404, f"item {item_id} not found")
        if item["workspace"] != workspace and leak not in leaks:
            if "forbidden-not-404" in leaks:
                raise HTTPException(403, "not yours")
            raise HTTPException(404, f"item {item_id} not found")
        return item

    def folder_of(workspace: str, folder_id: str, leak: str) -> dict[str, str]:
        folder = folders.get(folder_id)
        if folder is None or (folder["workspace"] != workspace and leak not in leaks):
            raise HTTPException(404, "folder not found")
        return folder

    @app.get("/items")
    def list_items(
        x_workspace: str = Header(),
        folder_id: str | None = None,
    ) -> dict[str, Any]:
        if folder_id is not None and "empty-filter" not in leaks:
            folder_of(x_workspace, folder_id, "filter")
        rows = [
            item
            for item in items.values()
            if (item["workspace"] == x_workspace or "list" in leaks)
            and (folder_id is None or item["folder"] == folder_id)
        ]
        if "count-only" in leaks and folder_id is not None:
            return {"count": len(rows)}
        return {"items": [item["title"] for item in rows]}

    @app.get("/items/{item_id}")
    def get_item(item_id: str, x_workspace: str = Header()) -> dict[str, str]:
        return {"title": item_of(x_workspace, item_id, "get")["title"]}

    @app.patch("/items/{item_id}")
    def rename_item(
        item_id: str, payload: Rename, x_workspace: str = Header()
    ) -> dict[str, str]:
        item = items.get(item_id)
        if item is not None and "blind-write" in leaks:
            # Writes first, checks after: the answer is a clean 404.
            item["title"] = payload.title
        item = item_of(x_workspace, item_id, "patch")
        item["title"] = payload.title
        return {"title": item["title"]}

    @app.delete("/items/{item_id}")
    def delete_item(item_id: str, x_workspace: str = Header()) -> dict[str, bool]:
        item_of(x_workspace, item_id, "delete")
        del items[item_id]
        return {"ok": True}

    @app.post("/pins", status_code=201)
    def pin_item(payload: Pin, x_workspace: str = Header()) -> dict[str, str]:
        folder_of(x_workspace, payload.folder_id, "pin")
        return {"pinned": item_of(x_workspace, payload.ref, "pin-ref")["title"]}

    @app.post("/imports", status_code=201)
    def import_items(payload: Import, x_workspace: str = Header()) -> dict[str, str]:
        return {"from": item_of(x_workspace, payload.ref, "import")["title"]}

    @app.post("/items/{item_id}/move")
    def move_item(
        item_id: str, folder_id: str, x_workspace: str = Header()
    ) -> dict[str, str]:
        item = item_of(x_workspace, item_id, "move")
        folder_of(x_workspace, folder_id, "move-target")
        item["folder"] = folder_id
        return {"folder": folder_id}

    @app.post("/items", status_code=201)
    def create_item(payload: NewItem, x_workspace: str = Header()) -> dict[str, str]:
        if "create-fk" in leaks and FOREIGN_FOLDER_OWNER.get(payload.folder_id) not in (
            None,
            x_workspace,
        ):
            # No workspace check; the database's composite foreign key stops
            # the insert and the app answers 500.
            raise RuntimeError("FOREIGN KEY constraint failed")
        try:
            folder = folder_of(x_workspace, payload.folder_id, "create")
        except HTTPException as exc:
            if "reference-400" in leaks:
                # Validation of a referenced id, as many apps answer it.
                raise HTTPException(400, "folder not found") from exc
            raise
        item_id = f"i{len(items)}"
        items[item_id] = {
            "workspace": x_workspace,
            "folder": payload.folder_id,
            "title": payload.title,
        }
        return {"id": item_id, "folder": folder["name"]}

    @app.post("/folders", status_code=201)
    def create_folder(
        payload: NewFolder, x_workspace: str = Header()
    ) -> dict[str, str]:
        folders[f"f{len(folders)}"] = {"workspace": x_workspace, "name": payload.name}
        return {"name": payload.name}

    @app.post("/links", status_code=201)
    def create_link(payload: Link, x_workspace: str = Header()) -> dict[str, str]:
        if payload.kind == "folder":
            if payload.folder_id is None or payload.other_item_id is not None:
                raise HTTPException(422, "a folder link names one folder")
            return {"linked": folder_of(x_workspace, payload.folder_id, "link")["name"]}
        if payload.other_item_id is None or payload.folder_id is not None:
            raise HTTPException(422, "an item link names one item")
        item = item_of(x_workspace, payload.other_item_id, "link-item")
        return {"linked": item["title"]}

    @app.post("/notes", status_code=201)
    def create_note(payload: Note, x_workspace: str = Header()) -> dict[str, str]:
        if payload.place is not None:
            folder_of(x_workspace, payload.place.folder_id, "note")
        return {"text": payload.text}

    @app.post("/notes/batch", status_code=201)
    def create_notes(payload: NoteBatch, x_workspace: str = Header()) -> dict[str, int]:
        for place in payload.places:
            folder_of(x_workspace, place.folder_id, "notes")
        return {"saved": len(payload.places)}

    @app.post("/shortcuts", status_code=201)
    def create_shortcut(
        payload: Shortcut, x_workspace: str = Header()
    ) -> dict[str, str]:
        return {"to": item_of(x_workspace, payload.folder_id, "shortcut")["title"]}

    @app.post("/folders/tidy")
    def tidy_folders(x_workspace: str = Header()) -> dict[str, int]:
        return {"tidied": 0}

    @app.post("/folders/{folder_id}/merge")
    def merge_folder(
        folder_id: str, payload: Merge, x_workspace: str = Header()
    ) -> dict[str, str]:
        folder_of(x_workspace, folder_id, "merge")
        target = folder_of(x_workspace, payload.target_folder_id, "merge-target")
        for item in items.values():
            if item["folder"] == folder_id:
                item["folder"] = payload.target_folder_id
        return {"into": target["name"]}

    @app.get("/folders/{folder_id}")
    def get_folder(folder_id: str, x_workspace: str = Header()) -> dict[str, str]:
        return {"name": folder_of(x_workspace, folder_id, "folder")["name"]}

    @app.get("/reports/{year}")
    def report(year: int, x_workspace: str = Header()) -> dict[str, int]:
        return {
            "year": year,
            "items": sum(
                1
                for item in items.values()
                if item["workspace"] == x_workspace or "report" in leaks
            ),
        }

    return app


FOREIGN = {
    "item_id": "ib",
    "folder_id": "fb",
    "target_folder_id": "fb",
    "other_item_id": "ib",
}
OWN = {
    "item_id": "ia",
    "folder_id": "fa",
    "target_folder_id": "fa2",
    "other_item_id": "ia",
}
MARKERS = ("B secret note", "B secret folder")
BODIES: dict[str, Any] = {
    "PATCH /items/{item_id}": {"title": "renamed by A"},
    "POST /items": lambda ids: {"title": "new", "folder_id": ids["folder_id"]},
    "POST /folders/{folder_id}/merge": lambda ids: {
        "target_folder_id": ids["target_folder_id"]
    },
    "POST /links": BodyVariants(
        lambda ids: {"kind": "folder", "folder_id": ids["folder_id"]},
        lambda ids: {"kind": "item", "other_item_id": ids["other_item_id"]},
    ),
    "POST /notes": lambda ids: {"text": "n", "place": {"folder_id": ids["folder_id"]}},
    "POST /notes/batch": lambda ids: {"places": [{"folder_id": ids["folder_id"]}]},
    "POST /shortcuts": lambda ids: {"folder_id": ids["folder_id"]},
    "POST /imports": lambda ids: {"ref": ids["item_id"], "count": 1},
    "POST /pins": lambda ids: {"folder_id": ids["folder_id"], "ref": ids["item_id"]},
}
# Writes that take no id anywhere: excluded with a reason, since an unprobed
# route fails assert_clean.
ID_FREE = {
    "POST /folders": "creates a folder from a name; takes no id",
    "POST /folders/tidy": "takes no id",
}
ROUTE_IDS = {
    "POST /shortcuts": RouteIds(foreign={"folder_id": "ib"}, own={"folder_id": "ia"})
}


def _probe(app: FastAPI, **overrides: Any) -> CrossWorkspaceProbeReport:
    kwargs: dict[str, Any] = {
        "client_a": asgi_probe_client(app, headers={"X-Workspace": "A"}),
        "client_b": asgi_probe_client(app, headers={"X-Workspace": "B"}),
        "foreign_ids": FOREIGN,
        "own_ids": OWN,
        "foreign_markers": MARKERS,
        "shared_values": {"year": "2026"},
        "bodies": BODIES,
        "route_ids": ROUTE_IDS,
        "excluded": ID_FREE,
    }
    kwargs.update(overrides)
    return asyncio.run(run_cross_workspace_probes(app.openapi(), **kwargs))


def _problems_about(report: CrossWorkspaceProbeReport, *words: str) -> list[str]:
    return [p for p in report.problems if all(word in p for word in words)]


def _only(report: CrossWorkspaceProbeReport, *words: str) -> None:
    assert _problems_about(report, *words), report.problems
    assert len(report.problems) == len(_problems_about(report, *words)), report.problems


def test_an_isolated_app_is_clean_and_every_id_route_is_probed() -> None:
    report = _probe(make_app())

    report.assert_clean()
    assert set(report.probed) == {
        "GET /items",
        "GET /items/{item_id}",
        "PATCH /items/{item_id}",
        "POST /items/{item_id}/move",
        "GET /folders/{folder_id}",
        "POST /items",
        "POST /folders/{folder_id}/merge",
        "POST /links",
        "POST /notes",
        "POST /notes/batch",
        "POST /shortcuts",
        "POST /imports",
        "POST /pins",
        "DELETE /items/{item_id}",
    }
    assert set(report.listed) == {"GET /items", "GET /reports/{year}"}
    assert report.unprobed == ()


def test_a_read_of_a_foreign_id_is_reported_with_the_leaked_data() -> None:
    report = _probe(make_app("get"))

    _only(report, "GET /items/{item_id}")
    assert _problems_about(report, "carries B's ['B secret note']")
    assert _problems_about(report, "A got 200")


def test_a_list_that_shows_another_workspace_is_reported() -> None:
    report = _probe(make_app("list"))

    assert _problems_about(report, "GET /items:", "B secret note")


def test_a_filter_that_accepts_a_foreign_id_is_reported() -> None:
    # GET /items?folder_id=<B's> answers a count: no marker, but not the
    # answer a never-existing folder gets.
    report = _probe(make_app("filter", "count-only"))

    _only(report, "GET /items [folder_id = B's]")
    assert _problems_about(report, "never existed")


def test_a_filter_that_answers_an_empty_200_for_any_unknown_id_is_clean() -> None:
    # GET /items?folder_id=<B's> filters A's items: none match, exactly as
    # for a folder that never existed. Nothing of B's is visible.
    _probe(make_app("empty-filter")).assert_clean()


def test_a_different_status_for_foreign_and_absent_ids_is_reported() -> None:
    # 403 refuses the request but tells A that B's id exists.
    report = _probe(make_app("forbidden-not-404"))

    assert _problems_about(report, "GET /items/{item_id}", "never existed")
    # Every route that looks up an item says so; nothing else does.
    assert all("item_id" in p or "/shortcuts" in p for p in report.problems), (
        report.problems
    )


def test_a_write_that_changes_b_and_then_answers_404_is_reported() -> None:
    report = _probe(make_app("blind-write"))

    _only(report, "B's response changed")
    assert _problems_about(report, "GET /items/{item_id} (/items/ib)")


def test_a_cross_workspace_target_is_found_only_with_own_ids() -> None:
    # Moving A's item into B's folder: with both ids foreign the item lookup
    # refuses first and hides the leak; A's own item id exposes it.
    report = _probe(make_app("move-target"))
    _only(report, "POST /items/{item_id}/move [folder_id = B's]")

    hidden = _probe(make_app("move-target"), own_ids={})
    assert not _problems_about(hidden, "move", "expected one of"), hidden.problems
    assert not _problems_about(hidden, "move", "never existed"), hidden.problems
    # ...and the runner says it could not check: no control without own ids.
    assert _problems_about(hidden, "POST /items/{item_id}/move", "no control")


def test_a_report_with_aggregates_of_b_is_caught_by_b_markers_only_if_named() -> None:
    # A count leaks no marker: the runner cannot see it, which is why lists
    # and reports also need the app's own aggregate tests.
    _probe(make_app("report")).assert_clean()


def test_every_id_parameter_needs_a_twin_or_an_exclusion() -> None:
    report = _probe(make_app(), foreign_ids={"item_id": "ib"})
    assert _problems_about(report, "GET /folders/{folder_id}", "no value for folder_id")
    assert _problems_about(report, "POST /items/{item_id}/move", "folder_id")
    assert _problems_about(report, "POST /items:", "no value for body field folder_id")

    excluded = _probe(
        make_app(),
        foreign_ids={"item_id": "ib"},
        foreign_markers=("B secret note",),
        excluded={
            **ID_FREE,
            "GET /folders/{folder_id}": "folders are shared by design",
            "POST /items/{item_id}/move": "covered by test_move",
            "POST /items": "covered by test_create",
            "POST /folders/{folder_id}/merge": "covered by test_merge",
            "POST /links": "covered by test_links",
            "POST /notes": "covered by test_notes",
            "POST /notes/batch": "covered by test_notes",
            "POST /shortcuts": "covered by test_shortcuts",
            "POST /pins": "covered by test_pins",
        },
    )
    excluded.assert_clean()
    assert "GET /folders/{folder_id}" in excluded.excluded


def test_exclusions_need_a_reason_and_a_real_route() -> None:
    report = _probe(
        make_app(),
        excluded={
            "GET /folders/{folder_id}": " ",
            "GET /no/such/route": "gone",
        },
    )

    assert _problems_about(report, "GET /folders/{folder_id}", "without a reason")
    assert _problems_about(report, "GET /no/such/route", "not in the OpenAPI")


def test_a_required_body_without_one_is_a_problem() -> None:
    # A 422 for a missing body would pass as a refusal and prove nothing.
    report = _probe(make_app("patch"), bodies={})

    assert _problems_about(report, "PATCH /items/{item_id}", "required body")
    assert _problems_about(report, "POST /items:", "folder_id")
    assert _problems_about(report, "POST /folders/{folder_id}/merge", "body")
    assert _problems_about(report, "POST /links:", "names folder_id, other_item_id")
    assert _problems_about(report, "POST /shortcuts:", "names folder_id")
    assert _problems_about(report, "POST /pins:", "names folder_id")
    assert len(report.problems) == 8, report.problems


def test_ids_inside_an_optional_sub_model_or_a_list_make_an_id_route() -> None:
    # Place | None is an anyOf in the schema, list[Place] an array of items:
    # the folder_id inside either still names another workspace's folder.
    report = _probe(
        make_app(),
        bodies={
            key: body
            for key, body in BODIES.items()
            if not key.startswith("POST /notes")
        },
    )

    _only(report, "names folder_id in its body")
    assert _problems_about(report, "POST /notes:")
    assert _problems_about(report, "POST /notes/batch:")


def test_a_create_that_accepts_a_foreign_id_in_its_body_is_reported() -> None:
    report = _probe(make_app("create"))

    _only(report, "POST /items [folder_id = B's]")
    assert _problems_about(report, "carries B's ['B secret folder']")
    assert _problems_about(report, "A got 201")


def test_a_body_reference_refused_with_400_like_an_absent_one_is_clean() -> None:
    _probe(make_app("reference-400")).assert_clean()


def test_a_merge_into_a_foreign_target_named_in_the_body_is_reported() -> None:
    # A's folder into B's: the source is A's own, only the body id is B's.
    report = _probe(make_app("merge-target"))

    _only(report, "POST /folders/{folder_id}/merge [target_folder_id = B's]")


def test_a_body_that_ignores_the_id_it_should_carry_is_reported() -> None:
    # A fixed body never sends B's folder: the probe would prove nothing.
    report = _probe(
        make_app("create"),
        bodies={**BODIES, "POST /items": {"title": "new", "folder_id": "fa"}},
    )

    _only(report, "POST /items", "no body in bodies carries ids['folder_id']")


def test_a_body_that_differs_by_type_is_probed_one_variant_at_a_time() -> None:
    report = _probe(make_app("link-item"))

    _only(report, "POST /links (body 2) [other_item_id = B's]")
    assert _problems_about(report, "carries B's ['B secret note']")


def test_a_body_that_a_own_request_cannot_pass_is_reported() -> None:
    # One body carrying both ids is invalid for every kind: A's request with
    # B's id and with a never-existing one get the same 422, which would pass
    # as a refusal while the item check leaks.
    report = _probe(
        make_app("link-item"),
        bodies={
            **BODIES,
            "POST /links": lambda ids: {
                "kind": "item",
                "folder_id": ids["folder_id"],
                "other_item_id": ids["other_item_id"],
            },
        },
    )

    _only(report, "POST /links", "A got 422 with its own ids")


def test_a_write_with_a_body_and_no_own_ids_has_no_control_and_says_so() -> None:
    report = _probe(make_app(), own_ids={"item_id": "ia"})

    assert _problems_about(report, "POST /links (body 1)", "no control", "folder_id")
    assert not _problems_about(report, "PATCH /items/{item_id}")


def test_a_wrong_foreign_id_is_reported_rather_than_passing() -> None:
    report = _probe(make_app(), foreign_ids={**FOREIGN, "item_id": "typo"})

    assert _problems_about(report, "B got 404 for its own ids")


def test_markers_must_be_visible_to_b() -> None:
    report = _probe(make_app(), foreign_markers=(*MARKERS, "never written"))

    _only(report, "'never written'", "proves nothing")


def test_body_callables_get_the_ids_of_each_request() -> None:
    seen: list[str] = []

    def rename(ids: Any) -> dict[str, str]:
        seen.append(ids["item_id"])
        return {"title": "renamed by A"}

    _probe(
        make_app(), bodies={**BODIES, "PATCH /items/{item_id}": rename}
    ).assert_clean()
    assert "ib" in seen
    assert any(value not in {"ia", "ib"} for value in seen)


def test_a_name_that_means_another_entity_on_one_route_takes_route_ids() -> None:
    # Without the override, B's folder id is sent where an item id belongs:
    # refused for being the wrong kind, and A's own folder id fails too.
    report = _probe(make_app("shortcut"), route_ids={})
    _only(report, "POST /shortcuts", "with its own ids")

    leak = _probe(make_app("shortcut"))
    _only(leak, "POST /shortcuts [folder_id = B's]")
    assert _problems_about(leak, "carries B's ['B secret note']")

    unknown = _probe(make_app(), route_ids={**ROUTE_IDS, "POST /nowhere": RouteIds()})
    _only(unknown, "POST /nowhere", "not in the OpenAPI")


def test_a_reference_only_the_database_refuses_is_reported_not_raised() -> None:
    # The app answers 500 for B's folder and 404 for an absent one: that
    # tells A which ids exist. The runner reports it instead of crashing.
    report = _probe(make_app("create-fk"))

    _only(report, "POST /items [folder_id = B's]")
    assert _problems_about(report, "A got 500")


def test_a_free_form_body_id_is_probed_and_controlled() -> None:
    # `ref` is no `_id` field, but the body carries ids["item_id"] in it.
    leak = _probe(make_app("import"))
    _only(leak, "POST /imports [item_id = B's]")

    # A body the app rejects anyway (count missing) is caught by the control.
    invalid = _probe(
        make_app("import"),
        bodies={**BODIES, "POST /imports": lambda ids: {"ref": ids["item_id"]}},
    )
    assert _problems_about(invalid, "POST /imports", "A got 422 with its own ids")


def test_a_body_for_a_route_that_carries_no_id_is_a_problem() -> None:
    report = _probe(
        make_app(),
        bodies={**BODIES, "POST /folders": {"name": "x"}},
        excluded={"POST /folders/tidy": "takes no id"},
    )

    _only(report, "POST /folders:", "carries an id")


def test_controls_delete_last_so_other_controls_keep_their_rows() -> None:
    # DELETE /items/ia would take the row PATCH and move need for their own
    # controls; the clean app stays clean only because DELETEs go last.
    _probe(make_app()).assert_clean()


def test_a_free_form_id_beside_a_schema_id_is_probed_too() -> None:
    # `ref` names an item next to the schema's folder_id: each is varied
    # alone and the control sends A's own item, not B's.
    report = _probe(make_app("pin-ref"))

    _only(report, "POST /pins [item_id = B's]")
    assert _problems_about(report, "carries B's ['B secret note']")


def test_the_in_process_client_hands_the_route_the_id_a_server_would() -> None:
    # The runner percent-encodes ids into the path. A server decodes the path
    # before routing, so an id such as a mail address must reach the handler
    # as it is stored, or the owner's own request already misses its row.
    app = FastAPI()

    @app.get("/accounts/{account_id}")
    async def account(account_id: str, request: Request) -> dict[str, str]:
        return {"id": account_id, "sent": request.scope["raw_path"].decode()}

    client = asgi_probe_client(app, headers={})
    response = asyncio.run(client(ProbeRequest("GET", "/accounts/a%40example.test%20x")))

    assert response.status == 200
    assert json.loads(response.text) == {
        "id": "a@example.test x",
        "sent": "/accounts/a%40example.test%20x",
    }


def _app_with_two_deleting_routes() -> tuple[FastAPI, dict[str, str]]:
    # Deleting an item also takes its tags. The controls run in OpenAPI
    # order, so the tags control comes after the item's DELETE and finds
    # A's item gone when both use the same row.
    items = {"ia": "A", "ib": "B"}
    app = FastAPI()

    def own_item(item_id: str, workspace: str) -> None:
        if items.get(item_id) != workspace:
            raise HTTPException(404, "item not found")

    @app.get("/items/{item_id}")
    def get_item(item_id: str, x_workspace: str = Header()) -> dict[str, str]:
        own_item(item_id, x_workspace)
        return {"title": f"{x_workspace} secret item"}

    @app.delete("/items/{item_id}")
    def delete_item(item_id: str, x_workspace: str = Header()) -> dict[str, bool]:
        own_item(item_id, x_workspace)
        del items[item_id]
        return {"deleted": True}

    @app.delete("/items/{item_id}/tags")
    def clear_tags(item_id: str, x_workspace: str = Header()) -> dict[str, bool]:
        own_item(item_id, x_workspace)
        return {"cleared": True}

    return app, items


def _probe_two_deleting_routes(**overrides: Any) -> CrossWorkspaceProbeReport:
    app, _items = _app_with_two_deleting_routes()
    kwargs: dict[str, Any] = {
        "client_a": asgi_probe_client(app, headers={"X-Workspace": "A"}),
        "client_b": asgi_probe_client(app, headers={"X-Workspace": "B"}),
        "foreign_ids": {"item_id": "ib"},
        "own_ids": {"item_id": "ia"},
        "foreign_markers": ["B secret item"],
    }
    kwargs.update(overrides)
    return asyncio.run(run_cross_workspace_probes(app.openapi(), **kwargs))


def test_controls_that_share_one_own_row_report_the_second_as_refused() -> None:
    report = _probe_two_deleting_routes()

    assert len(_problems_about(report, "A got 404 with its own ids")) == 1, report.problems


def test_fresh_own_ids_give_each_write_control_a_row_of_its_own() -> None:
    app, items = _app_with_two_deleting_routes()
    seeded: list[str] = []

    async def fresh_item(route_key: str) -> dict[str, str]:
        item_id = f"ia{len(seeded) + 1}"
        items[item_id] = "A"
        seeded.append(route_key)
        return {"item_id": item_id}

    report = asyncio.run(
        run_cross_workspace_probes(
            app.openapi(),
            client_a=asgi_probe_client(app, headers={"X-Workspace": "A"}),
            client_b=asgi_probe_client(app, headers={"X-Workspace": "B"}),
            foreign_ids={"item_id": "ib"},
            own_ids={"item_id": "ia"},
            foreign_markers=["B secret item"],
            fresh_own_ids=fresh_item,
        )
    )

    report.assert_clean()
    assert sorted(seeded) == ["DELETE /items/{item_id}", "DELETE /items/{item_id}/tags"]
    # The probes themselves still use own_ids: A's original row is untouched.
    assert items["ia"] == "A"


def test_fresh_own_ids_may_be_a_plain_function() -> None:
    app, items = _app_with_two_deleting_routes()

    def fresh_item(route_key: str) -> dict[str, str]:
        item_id = "ia-" + route_key.rsplit("/", 1)[-1]
        items[item_id] = "A"
        return {"item_id": item_id}

    report = asyncio.run(
        run_cross_workspace_probes(
            app.openapi(),
            client_a=asgi_probe_client(app, headers={"X-Workspace": "A"}),
            client_b=asgi_probe_client(app, headers={"X-Workspace": "B"}),
            foreign_ids={"item_id": "ib"},
            own_ids={"item_id": "ia"},
            foreign_markers=["B secret item"],
            fresh_own_ids=fresh_item,
        )
    )

    report.assert_clean()


def test_the_probe_client_hangs_up_only_once_the_whole_answer_came() -> None:
    # A route that stops work for a client who hung up (the kit's search)
    # must answer the probe as it answers a browser, not as if it had gone.
    app = FastAPI()

    @app.get("/watch")
    async def watch(request: Request) -> dict[str, bool]:
        await request.body()
        return {"gone": await request.is_disconnected()}

    client = asgi_probe_client(app, headers={"X-Workspace": "A"})
    response = asyncio.run(client(ProbeRequest(method="GET", path="/watch")))
    assert response.status == 200
    assert json.loads(response.text) == {"gone": False}


def test_the_probe_client_reads_a_streamed_download_to_its_end() -> None:
    # B's id past the first chunk of a download must reach the leak check.
    app = FastAPI()

    @app.get("/download")
    async def download() -> StreamingResponse:
        async def chunks() -> AsyncIterator[bytes]:
            for part in (b"header\n", b"B secret note\n", b"footer\n"):
                await asyncio.sleep(0.01)
                yield part

        return StreamingResponse(chunks(), media_type="text/csv")

    client = asgi_probe_client(app, headers={"X-Workspace": "A"})
    response = asyncio.run(client(ProbeRequest(method="GET", path="/download")))
    assert response.text == "header\nB secret note\nfooter\n"


def test_the_probe_client_still_ends_an_endless_stream() -> None:
    # Server-sent events never finish their body: the probe hangs up on them.
    app = FastAPI()

    @app.get("/events")
    async def events() -> StreamingResponse:
        async def forever() -> AsyncIterator[bytes]:
            while True:
                yield b"data: tick\n\n"
                await asyncio.sleep(0.01)

        return StreamingResponse(forever(), media_type="text/event-stream")

    client = asgi_probe_client(app, headers={"X-Workspace": "A"}, stream_seconds=0.2)
    response = asyncio.run(
        asyncio.wait_for(client(ProbeRequest(method="GET", path="/events")), 5)
    )
    assert response.status == 200
    assert response.text.startswith("data: tick")
