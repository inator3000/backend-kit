"""The disk file store: server-made paths, atomic writes that leave nothing
behind on failure, no symlinks followed, the disk reserve."""

from __future__ import annotations

import asyncio
import os
import time
from enum import StrEnum
from types import SimpleNamespace
from uuid import uuid4

import anyio
import pytest

from inator_backend_kit import DiskSpaceGuard, InsufficientStorageError
from inator_backend_kit import file_storage
from inator_backend_kit.file_storage import (
    DiskFileStore,
    write_all_then_commit,
    write_then_commit,
)


class Variant(StrEnum):
    ORIGINAL = "orig"
    THUMBNAIL = "thumb"


def _store(tmp_path, reserve: int = 0, free: int = 10**12) -> DiskFileStore[Variant]:
    stats = SimpleNamespace(f_bavail=free, f_frsize=1)
    guard = DiskSpaceGuard(tmp_path, reserve, statvfs=lambda _path: stats)
    return DiskFileStore(tmp_path / "files", guard, variants=Variant)


def test_variants_round_trip_under_server_made_paths(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id, file_id = uuid4(), uuid4()
    store.write(workspace_id, file_id, {Variant.ORIGINAL: b"raw", Variant.THUMBNAIL: b"small"})
    assert store.read(workspace_id, file_id, Variant.ORIGINAL) == b"raw"
    assert store.path(workspace_id, file_id, Variant.THUMBNAIL) == (
        tmp_path / "files" / workspace_id.hex / f"{file_id.hex}.thumb"
    )
    directory = tmp_path / "files" / workspace_id.hex
    assert sorted(os.listdir(directory)) == [f"{file_id.hex}.orig", f"{file_id.hex}.thumb"]
    assert directory.stat().st_mode & 0o777 == 0o700
    assert (directory / f"{file_id.hex}.orig").stat().st_mode & 0o777 == 0o600
    assert store.read(workspace_id, uuid4(), Variant.ORIGINAL) is None


def test_remove_drops_every_variant_and_a_missing_one_is_fine(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id, file_id = uuid4(), uuid4()
    store.write(workspace_id, file_id, {Variant.ORIGINAL: b"raw", Variant.THUMBNAIL: b"x"})
    store.remove(workspace_id, file_id)
    store.remove(workspace_id, file_id)
    assert os.listdir(tmp_path / "files" / workspace_id.hex) == []


def test_a_failed_write_leaves_no_variant_and_no_temporary(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    workspace_id, file_id = uuid4(), uuid4()
    real_replace = os.replace
    calls = []

    def failing_replace(source, target):
        calls.append(target)
        if len(calls) == 2:
            raise OSError("disk went away")
        real_replace(source, target)

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(OSError, match="disk went away"):
        store.write(workspace_id, file_id, {Variant.ORIGINAL: b"raw", Variant.THUMBNAIL: b"x"})
    assert os.listdir(tmp_path / "files" / workspace_id.hex) == []


def test_a_symlink_in_a_files_place_is_not_followed(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id, file_id = uuid4(), uuid4()
    secret = tmp_path / "secret"
    secret.write_bytes(b"not yours")
    path = store.path(workspace_id, file_id, Variant.ORIGINAL)
    path.parent.mkdir(parents=True)
    path.symlink_to(secret)
    with pytest.raises(OSError):
        store.read(workspace_id, file_id, Variant.ORIGINAL)


def test_a_disk_below_the_reserve_refuses_the_write(tmp_path) -> None:
    store = _store(tmp_path, reserve=1024, free=10)
    with pytest.raises(InsufficientStorageError):
        store.check_free_space()
    _store(tmp_path, reserve=1024, free=4096).check_free_space()


def test_the_default_guard_reads_the_reserve_from_the_environment(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DISK_RESERVE_BYTES", "12345")
    store = DiskFileStore(tmp_path, variants=Variant)
    assert store.guard.reserve_bytes == 12345


def test_ensure_root_creates_a_private_directory(tmp_path) -> None:
    store = _store(tmp_path)
    store.ensure_root()
    assert (tmp_path / "files").stat().st_mode & 0o777 == 0o700


def test_open_hands_out_the_checked_file_even_if_its_path_changes(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id, file_id = uuid4(), uuid4()
    store.write(workspace_id, file_id, {Variant.ORIGINAL: b"first bytes"})
    with store.open(workspace_id, file_id, Variant.ORIGINAL) as stored:
        assert stored.size == len(b"first bytes")
        store.remove(workspace_id, file_id)
        assert stored.handle.read() == b"first bytes"
    assert stored.handle.closed
    assert store.open(workspace_id, file_id, Variant.ORIGINAL) is None


def test_open_refuses_a_symlink_or_a_directory_in_a_files_place(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id, file_id = uuid4(), uuid4()
    secret = tmp_path / "secret"
    secret.write_bytes(b"not yours")
    path = store.path(workspace_id, file_id, Variant.ORIGINAL)
    path.parent.mkdir(parents=True)
    path.symlink_to(secret)
    with pytest.raises(OSError):
        store.open(workspace_id, file_id, Variant.ORIGINAL)
    store.path(workspace_id, file_id, Variant.THUMBNAIL).mkdir()
    with pytest.raises(OSError):
        store.open(workspace_id, file_id, Variant.THUMBNAIL)


def _variants_on_disk(tmp_path, workspace_id) -> list[str]:
    directory = tmp_path / "files" / workspace_id.hex
    return sorted(os.listdir(directory)) if directory.exists() else []


@pytest.mark.asyncio
async def test_write_then_commit_keeps_the_files_of_a_committed_row(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id, file_id = uuid4(), uuid4()

    async def commit() -> str:
        return "row"

    async def committed() -> bool:
        raise AssertionError("not asked when the commit succeeds")

    result = await write_then_commit(
        store, workspace_id, file_id, {Variant.ORIGINAL: b"raw"}, commit, committed=committed
    )
    assert result == "row"
    assert _variants_on_disk(tmp_path, workspace_id) == [f"{file_id.hex}.orig"]


@pytest.mark.asyncio
async def test_a_commit_refused_before_it_applied_removes_the_files(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id, file_id = uuid4(), uuid4()

    async def commit():
        raise LookupError("thing went away")

    async def committed() -> bool:
        return False

    with pytest.raises(LookupError):
        await write_then_commit(
            store,
            workspace_id,
            file_id,
            {Variant.ORIGINAL: b"raw", Variant.THUMBNAIL: b"x"},
            commit,
            committed=committed,
        )
    assert _variants_on_disk(tmp_path, workspace_id) == []


@pytest.mark.asyncio
async def test_a_failed_commit_whose_row_is_there_keeps_the_files(tmp_path) -> None:
    """The server applied the commit, the acknowledgement was lost: the row
    names the file, so the file must stay."""

    store = _store(tmp_path)
    workspace_id, file_id = uuid4(), uuid4()

    async def commit():
        raise ConnectionResetError("connection lost while awaiting COMMIT")

    async def committed() -> bool:
        return True

    with pytest.raises(ConnectionResetError):
        await write_then_commit(
            store, workspace_id, file_id, {Variant.ORIGINAL: b"raw"}, commit, committed=committed
        )
    assert _variants_on_disk(tmp_path, workspace_id) == [f"{file_id.hex}.orig"]


@pytest.mark.asyncio
async def test_an_unanswerable_commit_check_keeps_the_files(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    monkeypatch.setattr(file_storage, "COMMIT_CHECK_SECONDS", 0.05)

    async def commit():
        raise ConnectionResetError("lost")

    async def failing_check() -> bool:
        raise ConnectionRefusedError("database down")

    async def hanging_check() -> bool:
        await anyio.sleep(30)
        return False

    for check in (failing_check, hanging_check):
        workspace_id, file_id = uuid4(), uuid4()
        with pytest.raises(ConnectionResetError):
            await write_then_commit(
                store, workspace_id, file_id, {Variant.ORIGINAL: b"raw"}, commit, committed=check
            )
        assert _variants_on_disk(tmp_path, workspace_id) == [f"{file_id.hex}.orig"]


@pytest.mark.asyncio
async def test_a_cancelled_commit_still_decides_about_its_files(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id, file_id = uuid4(), uuid4()
    asked = []

    async def commit():
        await anyio.sleep(30)

    async def committed() -> bool:
        await anyio.sleep(0)
        asked.append(True)
        return False

    with anyio.move_on_after(0.05):
        await write_then_commit(
            store, workspace_id, file_id, {Variant.ORIGINAL: b"raw"}, commit, committed=committed
        )
    assert asked == [True]
    assert _variants_on_disk(tmp_path, workspace_id) == []


class _SlowDiskFileStore(DiskFileStore[Variant]):
    """Each variant takes a moment to write, like a large upload's fsync."""

    def _write_atomic(self, path, data) -> None:
        time.sleep(0.2)
        super()._write_atomic(path, data)


@pytest.mark.asyncio
async def test_an_upload_cancelled_by_asyncio_mid_write_leaves_no_files(tmp_path) -> None:
    # uvicorn's shutdown and asyncio.timeout cancel the task natively: the
    # await ends while the writer thread is still writing.
    stats = SimpleNamespace(f_bavail=10**12, f_frsize=1)
    guard = DiskSpaceGuard(tmp_path, 0, statvfs=lambda _path: stats)
    store = _SlowDiskFileStore(tmp_path / "files", guard, variants=Variant)
    workspace_id = uuid4()
    commits = []

    async def commit() -> None:
        commits.append(True)

    async def committed() -> bool:
        return False

    upload = asyncio.ensure_future(
        write_all_then_commit(
            store,
            workspace_id,
            {
                uuid4(): {Variant.ORIGINAL: b"o", Variant.THUMBNAIL: b"t"},
                uuid4(): {Variant.ORIGINAL: b"o"},
            },
            commit,
            committed=committed,
        )
    )
    await asyncio.sleep(0.3)
    upload.cancel()
    with pytest.raises(asyncio.CancelledError):
        await upload
    await asyncio.sleep(0.8)  # the writer thread finishes its file

    assert commits == []
    assert _variants_on_disk(tmp_path, workspace_id) == []


@pytest.mark.asyncio
async def test_a_commit_still_being_applied_is_asked_about_again(tmp_path, monkeypatch) -> None:
    """"Not known yet" (a COMMIT the server is still applying) is no answer:
    the check is repeated, and the files go only once it says it aborted."""

    store = _store(tmp_path)
    monkeypatch.setattr(file_storage, "COMMIT_CHECK_INTERVAL_SECONDS", 0.01)
    answers = iter([None, None, False])
    asked = []

    async def commit():
        raise ConnectionResetError("lost")

    async def committed() -> bool | None:
        answer = next(answers)
        asked.append(answer)
        return answer

    workspace_id, file_id = uuid4(), uuid4()
    with pytest.raises(ConnectionResetError):
        await write_then_commit(
            store, workspace_id, file_id, {Variant.ORIGINAL: b"raw"}, commit, committed=committed
        )
    assert asked == [None, None, False]
    assert _variants_on_disk(tmp_path, workspace_id) == []


@pytest.mark.asyncio
async def test_a_commit_never_known_keeps_the_files(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    monkeypatch.setattr(file_storage, "COMMIT_CHECK_SECONDS", 0.05)
    monkeypatch.setattr(file_storage, "COMMIT_CHECK_INTERVAL_SECONDS", 0.01)

    async def commit():
        raise ConnectionResetError("lost")

    async def in_progress() -> bool | None:
        return None

    workspace_id, file_id = uuid4(), uuid4()
    with pytest.raises(ConnectionResetError):
        await write_then_commit(
            store, workspace_id, file_id, {Variant.ORIGINAL: b"raw"}, commit, committed=in_progress
        )
    assert _variants_on_disk(tmp_path, workspace_id) == [f"{file_id.hex}.orig"]


@pytest.mark.asyncio
async def test_a_batch_whose_commit_answer_was_lost_keeps_every_file(tmp_path) -> None:
    """Several files, one transaction: the lost acknowledgement of its
    COMMIT keeps all of them, not just the first."""

    store = _store(tmp_path)
    workspace_id, first, second = uuid4(), uuid4(), uuid4()

    async def commit():
        raise ConnectionResetError("connection lost while awaiting COMMIT")

    async def committed() -> bool:
        return True

    with pytest.raises(ConnectionResetError):
        await write_all_then_commit(
            store,
            workspace_id,
            {first: {Variant.ORIGINAL: b"a"}, second: {Variant.ORIGINAL: b"b", Variant.THUMBNAIL: b"t"}},
            commit,
            committed=committed,
        )
    assert _variants_on_disk(tmp_path, workspace_id) == sorted(
        [f"{first.hex}.orig", f"{second.hex}.orig", f"{second.hex}.thumb"]
    )


@pytest.mark.asyncio
async def test_a_batch_that_surely_did_not_commit_removes_every_file(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id = uuid4()
    asked = []

    async def commit():
        raise LookupError("place went away")

    async def committed() -> bool:
        asked.append(True)
        return False

    with pytest.raises(LookupError):
        await write_all_then_commit(
            store,
            workspace_id,
            {uuid4(): {Variant.ORIGINAL: b"a"}, uuid4(): {Variant.ORIGINAL: b"b"}},
            commit,
            committed=committed,
        )
    assert asked == [True]  # one decision for the whole batch
    assert _variants_on_disk(tmp_path, workspace_id) == []


@pytest.mark.asyncio
async def test_a_batch_that_committed_returns_the_commit_result(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id, first, second = uuid4(), uuid4(), uuid4()

    async def commit() -> str:
        return "rows"

    async def committed() -> bool:
        raise AssertionError("not asked when the commit succeeds")

    result = await write_all_then_commit(
        store,
        workspace_id,
        {first: {Variant.ORIGINAL: b"a"}, second: {Variant.ORIGINAL: b"b"}},
        commit,
        committed=committed,
    )
    assert result == "rows"
    assert _variants_on_disk(tmp_path, workspace_id) == sorted(
        [f"{first.hex}.orig", f"{second.hex}.orig"]
    )


@pytest.mark.asyncio
async def test_a_batch_whose_write_fails_removes_the_written_files_and_never_commits(
    tmp_path, monkeypatch
) -> None:
    store = _store(tmp_path)
    workspace_id, first, second = uuid4(), uuid4(), uuid4()
    real_write = store.write

    def write(workspace, file_id, contents):
        if file_id == second:
            raise OSError("disk went away")
        real_write(workspace, file_id, contents)

    monkeypatch.setattr(store, "write", write)

    async def commit():
        raise AssertionError("no commit after a failed write")

    async def committed() -> bool:
        raise AssertionError("nothing to decide")

    with pytest.raises(OSError, match="disk went away"):
        await write_all_then_commit(
            store,
            workspace_id,
            {first: {Variant.ORIGINAL: b"a"}, second: {Variant.ORIGINAL: b"b"}},
            commit,
            committed=committed,
        )
    assert _variants_on_disk(tmp_path, workspace_id) == []


@pytest.mark.asyncio
async def test_a_batch_that_reaches_the_disk_reserve_stores_nothing(tmp_path) -> None:
    """The reserve is asked before every file of a batch: once the batch has
    eaten into it, the next file is refused (507) and the batch leaves
    nothing behind."""

    stats = SimpleNamespace(f_bavail=10_000, f_frsize=1)
    store = DiskFileStore(
        tmp_path / "files",
        DiskSpaceGuard(tmp_path, 5_000, statvfs=lambda _path: stats),
        variants=Variant,
    )
    real_write = store.write
    writes = []

    def write(workspace, file_id, contents):
        writes.append(file_id)
        real_write(workspace, file_id, contents)
        stats.f_bavail -= sum(len(data) for data in contents.values())

    store.write = write
    workspace_id = uuid4()

    async def commit():
        raise AssertionError("no commit for a refused batch")

    async def committed() -> bool:
        raise AssertionError("nothing to decide")

    with pytest.raises(InsufficientStorageError):
        await write_all_then_commit(
            store,
            workspace_id,
            {uuid4(): {Variant.ORIGINAL: b"x" * 3_000} for _ in range(3)},
            commit,
            committed=committed,
        )
    assert len(writes) == 2
    assert _variants_on_disk(tmp_path, workspace_id) == []

    # Already below the reserve: refused before the first write.
    stats.f_bavail = 4_000
    writes.clear()
    with pytest.raises(InsufficientStorageError):
        await write_all_then_commit(
            store, uuid4(), {uuid4(): {Variant.ORIGINAL: b"x"}}, commit, committed=committed
        )
    assert writes == []
