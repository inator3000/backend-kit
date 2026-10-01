"""The cross-workspace probe runner finds the leaks an app can have.

The app under test is a small two-workspace FastAPI service whose handlers
can be switched to each kind of leak the runner exists to catch.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from inator_backend_kit.workspace_testing import (
    CrossWorkspaceProbeReport,
    asgi_probe_client,
    run_cross_workspace_probes,
)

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
    def create_folder(payload: NewFolder, x_workspace: str = Header()) -> dict[str, str]:
        folders[f"f{len(folders)}"] = {"workspace": x_workspace, "name": payload.name}
        return {"name": payload.name}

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


FOREIGN = {"item_id": "ib", "folder_id": "fb", "target_folder_id": "fb"}
OWN = {"item_id": "ia", "folder_id": "fa", "target_folder_id": "fa2"}
MARKERS = ("B secret note", "B secret folder")
BODIES: dict[str, Any] = {
    "PATCH /items/{item_id}": {"title": "renamed by A"},
    "POST /items": lambda ids: {"title": "new", "folder_id": ids["folder_id"]},
    "POST /folders/{folder_id}/merge": lambda ids: {
        "target_folder_id": ids["target_folder_id"]
    },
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
    }
    kwargs.update(overrides)
    return asyncio.run(run_cross_workspace_probes(app.openapi(), **kwargs))


def _problems_about(report: CrossWorkspaceProbeReport, *words: str) -> list[str]:
    return [p for p in report.problems if all(word in p for word in words)]


def _only(report: CrossWorkspaceProbeReport, *words: str) -> None:
    assert _problems_about(report, *words), report.problems
    assert len(report.problems) == len(_problems_about(report, *words)), (
        report.problems
    )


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
    }
    assert set(report.listed) == {"GET /items", "GET /reports/{year}"}
    # Takes no id anywhere: not called, but named so that nothing is
    # skipped silently.
    assert report.unprobed == ("POST /folders", "POST /folders/tidy")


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
    assert all("item_id" in p for p in report.problems), report.problems


def test_a_write_that_changes_b_and_then_answers_404_is_reported() -> None:
    report = _probe(make_app("blind-write"))

    _only(report, "B's response changed")
    assert _problems_about(report, "GET /items/{item_id} (/items/ib)")


def test_a_cross_workspace_target_is_found_only_with_own_ids() -> None:
    # Moving A's item into B's folder: with both ids foreign the item lookup
    # refuses first and hides the leak; A's own item id exposes it.
    report = _probe(make_app("move-target"))
    _only(report, "POST /items/{item_id}/move [folder_id = B's]")

    _probe(make_app("move-target"), own_ids={}).assert_clean()


def test_a_report_with_aggregates_of_b_is_caught_by_b_markers_only_if_named() -> (
    None
):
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
            "GET /folders/{folder_id}": "folders are shared by design",
            "POST /items/{item_id}/move": "covered by test_move",
            "POST /items": "covered by test_create",
            "POST /folders/{folder_id}/merge": "covered by test_merge",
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
    assert len(report.problems) == 3, report.problems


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

    _only(report, "POST /items", "folder_id", "does not")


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
