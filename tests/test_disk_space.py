from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import APIRouter, FastAPI

from inator_backend_kit.app import setup_inator_app
from inator_backend_kit.disk_space import (
    DEFAULT_DISK_RESERVE_BYTES,
    DISK_RESERVE_BYTES_ENV,
    INSUFFICIENT_STORAGE,
    DiskSpaceGuard,
    disk_reserve_bytes_from_env,
)
from inator_backend_kit.errors import ErrorKind, InsufficientStorageError
from inator_backend_kit.http_errors import (
    application_error_http_spec,
    install_application_error_handler,
)
from inator_backend_kit.readiness import NotReady
from inator_backend_kit.wiring import AuthBundle


MiB = 1024 * 1024
FRAGMENT = 4096


@dataclass
class FakeFilesystem:
    """A ``statvfs`` stand-in whose free space the test controls.

    ``f_bfree`` (all free blocks, including the root reserve) and ``f_bsize``
    (the preferred I/O size) are deliberately different from ``f_bavail`` and
    ``f_frsize`` so that reading the wrong pair is visible.
    """

    free_bytes: int
    queried: list[str] = field(default_factory=list)

    def statvfs(self, path: str) -> Any:
        self.queried.append(path)
        return SimpleNamespace(
            f_bsize=2 * FRAGMENT,
            f_frsize=FRAGMENT,
            f_bfree=self.free_bytes // FRAGMENT + 100,
            f_bavail=self.free_bytes // FRAGMENT,
        )


def _guard(free_bytes: int, reserve_bytes: int = DEFAULT_DISK_RESERVE_BYTES):
    filesystem = FakeFilesystem(free_bytes)
    guard = DiskSpaceGuard(
        "/srv/store",
        reserve_bytes,
        statvfs=filesystem.statvfs,
    )
    return guard, filesystem


def test_free_bytes_is_what_an_unprivileged_writer_can_use() -> None:
    guard, filesystem = _guard(40 * MiB)

    assert guard.free_bytes() == 40 * MiB
    assert filesystem.queried == ["/srv/store"]


def test_default_statvfs_reads_the_real_filesystem(tmp_path: Path) -> None:
    guard = DiskSpaceGuard(tmp_path, 0)

    free = guard.free_bytes()

    assert free > 0
    # Between the two calls the disk may move a little; a fragment is plenty.
    assert abs(free - shutil.disk_usage(tmp_path).free) <= 64 * MiB
    guard.check()
    with pytest.raises(FileNotFoundError):
        DiskSpaceGuard(tmp_path / "missing", 0).free_bytes()


def test_check_refuses_a_write_below_the_reserve(
    caplog: pytest.LogCaptureFixture,
) -> None:
    guard, _ = _guard(DEFAULT_DISK_RESERVE_BYTES - FRAGMENT)

    with caplog.at_level(logging.WARNING, logger="inator_backend_kit.disk_space"):
        with pytest.raises(InsufficientStorageError) as raised:
            guard.check()

    error = raised.value
    assert error.code == INSUFFICIENT_STORAGE
    assert error.kind is ErrorKind.INSUFFICIENT_STORAGE
    assert error.message == "Not enough free disk space to store this write"
    assert dict(error.params) == {}
    assert "/srv/store" in caplog.text
    assert f"free_bytes={DEFAULT_DISK_RESERVE_BYTES - FRAGMENT}" in caplog.text
    assert f"reserve_bytes={DEFAULT_DISK_RESERVE_BYTES}" in caplog.text


@pytest.mark.parametrize(
    "free_bytes",
    (DEFAULT_DISK_RESERVE_BYTES, DEFAULT_DISK_RESERVE_BYTES + FRAGMENT),
    ids=("exactly-the-reserve", "above-the-reserve"),
)
@pytest.mark.asyncio
async def test_check_and_readiness_pass_at_and_above_the_reserve(
    free_bytes: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    guard, _ = _guard(free_bytes)

    with caplog.at_level(logging.WARNING, logger="inator_backend_kit.disk_space"):
        guard.check()
        outcome = await guard.readiness_check(None)

    assert outcome is None
    assert caplog.text == ""


@pytest.mark.asyncio
async def test_readiness_check_reports_not_ready_below_the_reserve() -> None:
    guard, _ = _guard(DEFAULT_DISK_RESERVE_BYTES - FRAGMENT)

    outcome = await guard.readiness_check(None)

    assert isinstance(outcome, NotReady)
    assert outcome.reason == (
        "insufficient_storage: free disk space is below the configured reserve"
    )


@pytest.mark.asyncio
async def test_free_space_is_measured_on_every_call() -> None:
    """Freeing space is enough to recover; nothing is cached or latched."""

    guard, filesystem = _guard(0, reserve_bytes=1 * MiB)

    with pytest.raises(InsufficientStorageError):
        guard.check()
    assert await guard.readiness_check(None) is not None

    filesystem.free_bytes = 2 * MiB

    guard.check()
    assert await guard.readiness_check(None) is None


def test_reserve_zero_never_refuses() -> None:
    guard, _ = _guard(0, reserve_bytes=0)

    guard.check()


def test_the_error_code_can_be_namespaced_by_the_app() -> None:
    filesystem = FakeFilesystem(0)
    guard = DiskSpaceGuard(
        "/srv/store",
        1 * MiB,
        statvfs=filesystem.statvfs,
        error_code="replay.insufficient_storage",
    )

    with pytest.raises(InsufficientStorageError) as raised:
        guard.check()

    assert raised.value.code == "replay.insufficient_storage"


def test_guard_rejects_invalid_configuration() -> None:
    filesystem = FakeFilesystem(0)

    with pytest.raises(ValueError):
        DiskSpaceGuard("/srv/store", -1, statvfs=filesystem.statvfs)
    with pytest.raises(TypeError):
        DiskSpaceGuard("/srv/store", True, statvfs=filesystem.statvfs)
    with pytest.raises(TypeError):
        DiskSpaceGuard("/srv/store", "512", statvfs=filesystem.statvfs)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        DiskSpaceGuard("", 1, statvfs=filesystem.statvfs)
    with pytest.raises(TypeError):
        DiskSpaceGuard(b"/srv/store", 1, statvfs=filesystem.statvfs)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        DiskSpaceGuard("/srv/store", 1, statvfs="os.statvfs")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        DiskSpaceGuard(
            "/srv/store",
            1,
            statvfs=filesystem.statvfs,
            error_code="Not A Code",
        )


def test_reserve_from_env_defaults_to_512_mib() -> None:
    assert DEFAULT_DISK_RESERVE_BYTES == 512 * MiB
    assert DISK_RESERVE_BYTES_ENV == "DISK_RESERVE_BYTES"
    assert disk_reserve_bytes_from_env({}) == 512 * MiB


def test_reserve_from_env_reads_plain_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    assert disk_reserve_bytes_from_env({"DISK_RESERVE_BYTES": "1048576"}) == MiB
    assert disk_reserve_bytes_from_env({"DISK_RESERVE_BYTES": "0"}) == 0
    assert (
        disk_reserve_bytes_from_env(
            {"REPLAY_DISK_RESERVE_BYTES": "7"},
            name="REPLAY_DISK_RESERVE_BYTES",
        )
        == 7
    )

    monkeypatch.setenv("DISK_RESERVE_BYTES", "2097152")
    assert disk_reserve_bytes_from_env() == 2 * MiB


@pytest.mark.parametrize(
    "raw",
    ("512MiB", "-1", " 5", "5 ", "", "1e6", "0x10"),
)
def test_reserve_from_env_refuses_anything_but_plain_bytes(raw: str) -> None:
    with pytest.raises(RuntimeError, match="DISK_RESERVE_BYTES"):
        disk_reserve_bytes_from_env({"DISK_RESERVE_BYTES": raw})


def _store_app(guard: DiskSpaceGuard) -> FastAPI:
    """The smallest kit-built app with one file store behind the guard."""

    app = FastAPI()
    install_application_error_handler(
        app,
        catalog={
            INSUFFICIENT_STORAGE: application_error_http_spec(
                ErrorKind.INSUFFICIENT_STORAGE
            ),
        },
    )
    written: list[str] = []

    @app.post("/api/chunks", status_code=201)
    async def store_chunk(payload: dict[str, str]) -> dict[str, int]:
        guard.check()
        written.append(payload["name"])
        return {"stored": len(written)}

    @app.get("/api/chunks")
    async def list_chunks() -> list[str]:
        return written

    class HealthySession:
        async def execute(self, _statement) -> None:
            return None

    async def get_db():
        yield HealthySession()

    empty_router = APIRouter()
    setup_inator_app(
        app,
        auth=AuthBundle(empty_router, empty_router, empty_router),
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        readiness_checks=(guard.readiness_check,),
    )
    return app


@pytest.mark.asyncio
async def test_kit_app_refuses_writes_and_readiness_while_below_the_reserve() -> None:
    """Below the reserve: 507 on writes, 503 on /api/ready, reads and liveness up.

    Once space is freed, the same process serves writes again with no restart.
    """

    filesystem = FakeFilesystem(0)
    guard = DiskSpaceGuard("/srv/store", 1 * MiB, statvfs=filesystem.statvfs)
    transport = httpx.ASGITransport(app=_store_app(guard))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        ready = await client.get("/api/ready")
        health = await client.get("/api/health")
        write = await client.post("/api/chunks", json={"name": "a"})
        read = await client.get("/api/chunks")

        assert ready.status_code == 503
        assert ready.json() == {
            "ok": False,
            "reason": (
                "insufficient_storage: free disk space is below the configured reserve"
            ),
        }
        assert health.status_code == 200
        assert write.status_code == 507
        assert write.json() == {
            "detail": {
                "code": "insufficient_storage",
                "message": "Not enough free disk space to store this write",
            }
        }
        assert read.status_code == 200
        assert read.json() == []

        filesystem.free_bytes = 2 * MiB

        ready = await client.get("/api/ready")
        write = await client.post("/api/chunks", json={"name": "a"})
        read = await client.get("/api/chunks")

        assert ready.status_code == 200
        assert write.status_code == 201
        assert read.json() == ["a"]


@pytest.mark.asyncio
async def test_kit_app_readiness_fails_closed_when_the_store_is_missing(
    tmp_path: Path,
) -> None:
    guard = DiskSpaceGuard(tmp_path / "missing", 0, statvfs=os.statvfs)
    transport = httpx.ASGITransport(app=_store_app(guard))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        ready = await client.get("/api/ready")

    assert ready.status_code == 503
    assert ready.json() == {"ok": False}
