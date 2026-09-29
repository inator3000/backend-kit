from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI
import pytest

from inator_backend_kit.openapi_export import (
    atomic_write_text,
    openapi_export_main,
    serialize_openapi,
)
from inator_backend_kit.version import LOCAL_VERSION


def test_serialize_openapi_is_stable_and_human_readable() -> None:
    assert serialize_openapi({"z": 1, "a": {"b": 2}}) == (
        '{\n  "a": {\n    "b": 2\n  },\n  "z": 1\n}\n'
    )


def test_atomic_write_text_replaces_existing_file(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "openapi.json"
    atomic_write_text(target, "first\n")
    atomic_write_text(target, "second\n")
    assert target.read_text(encoding="utf-8") == "second\n"
    assert list(target.parent.iterdir()) == [target]


def test_openapi_export_main_generates_and_checks(tmp_path: Path) -> None:
    target = tmp_path / "openapi.json"

    def factory() -> dict[str, str]:
        return {"openapi": "3.1.0"}

    assert openapi_export_main(factory, argv=["--output", str(target)]) == 0
    assert openapi_export_main(
        factory,
        argv=["--output", str(target), "--check"],
    ) == 0


def test_openapi_export_main_rejects_stale_snapshot(tmp_path: Path) -> None:
    target = tmp_path / "openapi.json"
    target.write_text("stale\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        openapi_export_main(
            lambda: {"openapi": "3.1.0"},
            argv=["--output", str(target), "--check"],
        )


def test_tracked_contract_does_not_depend_on_the_build_version(
    tmp_path: Path,
) -> None:
    target = tmp_path / "openapi.json"
    local_build = FastAPI(version=LOCAL_VERSION)
    release_build = FastAPI(version="1.4.0")

    assert openapi_export_main(local_build.openapi, argv=["--output", str(target)]) == 0
    # A release job runs the snapshot check with its tag's APP_VERSION.
    assert openapi_export_main(
        release_build.openapi,
        argv=["--output", str(target), "--check"],
    ) == 0
    assert json.loads(target.read_text(encoding="utf-8"))["info"]["version"] == (
        LOCAL_VERSION
    )
    assert release_build.openapi()["info"]["version"] == "1.4.0"
