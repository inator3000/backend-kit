"""The disk file store: server-made paths, atomic writes that leave nothing
behind on failure, no symlinks followed, the disk reserve."""

from __future__ import annotations

import os
from enum import StrEnum
from types import SimpleNamespace
from uuid import uuid4

import pytest

from inator_backend_kit import DiskSpaceGuard, InsufficientStorageError
from inator_backend_kit.file_storage import DiskFileStore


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
