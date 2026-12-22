"""Reconciling a file store with its rows: what is reported, what --delete
removes, and what is never touched."""

from __future__ import annotations

import io
import os
import time
from enum import StrEnum
from types import SimpleNamespace
from uuid import uuid4

import pytest

from inator_backend_kit import DiskSpaceGuard
from inator_backend_kit.file_reconcile import (
    ReconcileTarget,
    StoredFileRef,
    delete_orphans,
    reconcile_cli,
    reconcile_file_store,
)
from inator_backend_kit.file_storage import DiskFileStore
from inator_backend_kit.runtime_launcher import MULTIPART_SPOOL_NAME


class Variant(StrEnum):
    ORIGINAL = "orig"
    THUMBNAIL = "thumb"


HOUR = 3600


def _store(tmp_path) -> DiskFileStore[Variant]:
    stats = SimpleNamespace(f_bavail=10**12, f_frsize=1)
    guard = DiskSpaceGuard(tmp_path, 0, statvfs=lambda _path: stats)
    return DiskFileStore(tmp_path / "files", guard, variants=Variant)


def _age(path, hours: float) -> None:
    then = time.time() - hours * HOUR
    os.utime(path, (then, then), follow_symlinks=False)


def _stored(store, workspace_id, variants=(Variant.ORIGINAL, Variant.THUMBNAIL), hours=2.0):
    file_id = uuid4()
    store.write(workspace_id, file_id, {variant: b"bytes" for variant in variants})
    for variant in variants:
        _age(store.path(workspace_id, file_id, variant), hours)
    return file_id


@pytest.mark.asyncio
async def test_an_agreeing_store_is_clean(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id = uuid4()
    photo = _stored(store, workspace_id)
    document = _stored(store, workspace_id, variants=(Variant.ORIGINAL,))
    rows = [
        StoredFileRef.of(workspace_id, photo, [Variant.ORIGINAL, Variant.THUMBNAIL]),
        StoredFileRef.of(workspace_id, document, [Variant.ORIGINAL], optional=[Variant.THUMBNAIL]),
    ]
    report = await reconcile_file_store(store.root, Variant, rows)
    assert report.clean
    assert report.referenced_rows == 2


@pytest.mark.asyncio
async def test_unreferenced_missing_and_temporaries_are_reported_and_nothing_changes(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id = uuid4()
    kept = _stored(store, workspace_id)
    orphan = _stored(store, workspace_id)
    fresh = _stored(store, workspace_id, hours=0)
    gone = uuid4()
    # A document row whose stored object has a thumbnail it does not have.
    document = _stored(store, workspace_id)
    directory = store.root / workspace_id.hex
    temporary = directory / f".{kept.hex}.orig.{'ab' * 8}.tmp"
    temporary.write_bytes(b"half")
    _age(temporary, 3)
    spool = store.root / MULTIPART_SPOOL_NAME
    spool.mkdir()
    (spool / "tmpabc123").write_bytes(b"spooled")
    _age(spool / "tmpabc123", 3)
    (directory / "notes.txt").write_text("someone's")
    (store.root / "lost+found").mkdir()
    rows = [
        StoredFileRef.of(workspace_id, kept, [Variant.ORIGINAL, Variant.THUMBNAIL]),
        StoredFileRef.of(workspace_id, gone, [Variant.ORIGINAL]),
        StoredFileRef.of(workspace_id, document, [Variant.ORIGINAL]),
    ]
    before = sorted(p for p in store.root.rglob("*"))

    report = await reconcile_file_store(store.root, Variant, rows)

    assert set(report.unreferenced) == {
        store.path(workspace_id, orphan, Variant.ORIGINAL),
        store.path(workspace_id, orphan, Variant.THUMBNAIL),
        store.path(workspace_id, document, Variant.THUMBNAIL),
    }
    assert [(item.file_id, item.variant) for item in report.missing] == [(gone, "orig")]
    assert set(report.stale_temporaries) == {temporary, spool / "tmpabc123"}
    assert set(report.unrecognised) == {directory / "notes.txt", store.root / "lost+found"}
    assert report.recent == 2  # the fresh upload's two variants: its row may be committing
    assert not report.clean
    assert sorted(p for p in store.root.rglob("*")) == before
    assert store.path(workspace_id, fresh, Variant.ORIGINAL).exists()


@pytest.mark.asyncio
async def test_delete_removes_only_old_orphans_and_temporaries(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id = uuid4()
    kept = _stored(store, workspace_id)
    orphan = _stored(store, workspace_id)
    fresh = _stored(store, workspace_id, hours=0)
    temporary = store.root / workspace_id.hex / f".{kept.hex}.orig.{'cd' * 8}.tmp"
    temporary.write_bytes(b"half")
    _age(temporary, 3)
    stranger = store.root / workspace_id.hex / "notes.txt"
    stranger.write_text("someone's")
    rows = [StoredFileRef.of(workspace_id, kept, [Variant.ORIGINAL, Variant.THUMBNAIL])]

    report = delete_orphans(await reconcile_file_store(store.root, Variant, rows))

    assert set(report.deleted) == {
        store.path(workspace_id, orphan, Variant.ORIGINAL),
        store.path(workspace_id, orphan, Variant.THUMBNAIL),
        temporary,
    }
    assert sorted(os.listdir(store.root / workspace_id.hex)) == sorted(
        [
            f"{kept.hex}.orig",
            f"{kept.hex}.thumb",
            f"{fresh.hex}.orig",
            f"{fresh.hex}.thumb",
            "notes.txt",
        ]
    )


@pytest.mark.asyncio
async def test_delete_rechecks_a_path_that_changed_since_the_report(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id = uuid4()
    orphan = _stored(store, workspace_id, variants=(Variant.ORIGINAL,))
    report = await reconcile_file_store(store.root, Variant, [])
    path = store.path(workspace_id, orphan, Variant.ORIGINAL)
    assert report.unreferenced == (path,)
    # Rewritten meanwhile (a restore putting it back): young again, so it stays.
    path.write_bytes(b"restored")

    assert delete_orphans(report).deleted == ()
    assert path.read_bytes() == b"restored"


@pytest.mark.asyncio
async def test_a_symlink_in_the_store_is_unrecognised_and_its_target_untouched(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id = uuid4()
    outside = tmp_path / "outside"
    outside.write_bytes(b"keep me")
    link = store.root / workspace_id.hex / f"{uuid4().hex}.orig"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)
    _age(link, 5)

    report = delete_orphans(await reconcile_file_store(store.root, Variant, []))

    assert report.unrecognised == (link,)
    assert report.deleted == ()
    assert link.is_symlink() and outside.read_bytes() == b"keep me"


@pytest.mark.asyncio
async def test_an_upload_committed_while_the_rows_are_read_is_not_missing(tmp_path) -> None:
    """The scan runs first; a row whose file was written after the scan passed
    its directory is checked again on disk. Skipped names are another store's."""

    store = _store(tmp_path)
    workspace_id = uuid4()
    (store.root / ".imports").mkdir(parents=True)
    file_id = uuid4()

    async def rows():
        store.write(workspace_id, file_id, {Variant.ORIGINAL: b"just now"})

        async def generate():
            yield StoredFileRef.of(workspace_id, file_id, [Variant.ORIGINAL])

        return generate()

    report = await reconcile_file_store(store.root, Variant, rows, skip={".imports"})
    assert report.clean
    assert report.referenced_rows == 1


@pytest.mark.asyncio
async def test_the_cli_is_a_dry_run_unless_asked_and_says_what_is_left(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id = uuid4()
    kept = _stored(store, workspace_id, variants=(Variant.ORIGINAL,))
    orphan = _stored(store, workspace_id)

    async def rows():
        return [StoredFileRef.of(workspace_id, kept, [Variant.ORIGINAL])]

    targets = [ReconcileTarget("photos", store.root, Variant, rows)]
    out = io.StringIO()
    assert await reconcile_cli([], targets, out=out) == 1
    assert "unreferenced files: 2" in out.getvalue()
    assert store.path(workspace_id, orphan, Variant.ORIGINAL).exists()

    out = io.StringIO()
    assert await reconcile_cli(["--delete"], targets, out=out) == 0
    assert "deleted: 2" in out.getvalue()
    assert not store.path(workspace_id, orphan, Variant.ORIGINAL).exists()
    assert store.path(workspace_id, kept, Variant.ORIGINAL).exists()

    out = io.StringIO()
    assert await reconcile_cli([], targets, out=out) == 0
    assert "in agreement" in out.getvalue()


@pytest.mark.asyncio
async def test_the_cli_reports_missing_rows_as_unfinished_even_after_delete(tmp_path) -> None:
    store = _store(tmp_path)
    workspace_id = uuid4()

    async def rows():
        return [StoredFileRef.of(workspace_id, uuid4(), [Variant.ORIGINAL])]

    out = io.StringIO()
    status = await reconcile_cli(
        ["--delete"], [ReconcileTarget("photos", store.root, Variant, rows)], out=out
    )
    assert status == 1
    assert "rows whose file is missing: 1" in out.getvalue()


@pytest.mark.asyncio
async def test_a_missing_store_root_is_every_row_missing(tmp_path) -> None:
    workspace_id = uuid4()
    rows = [StoredFileRef.of(workspace_id, uuid4(), [Variant.ORIGINAL])]
    report = await reconcile_file_store(tmp_path / "not-mounted", Variant, rows)
    assert len(report.missing) == 1


@pytest.mark.asyncio
async def test_deleting_young_files_needs_the_application_stopped(tmp_path, capsys) -> None:
    """A grace below the default with --delete would remove an upload whose row
    is about to commit; it is refused unless the application is stopped."""

    store = _store(tmp_path)
    workspace_id = uuid4()
    kept = _stored(store, workspace_id, variants=(Variant.ORIGINAL,))
    young = _stored(store, workspace_id, variants=(Variant.ORIGINAL,), hours=0.1)

    async def rows():
        return [StoredFileRef.of(workspace_id, kept, [Variant.ORIGINAL])]

    targets = [ReconcileTarget("photos", store.root, Variant, rows)]
    with pytest.raises(SystemExit):
        await reconcile_cli(["--delete", "--grace-hours", "0"], targets, out=io.StringIO())
    assert "--application-stopped" in capsys.readouterr().err
    assert store.path(workspace_id, young, Variant.ORIGINAL).exists()

    # A dry run with any grace is fine; so is a stopped application.
    assert await reconcile_cli(["--grace-hours", "0"], targets, out=io.StringIO()) == 1
    status = await reconcile_cli(
        ["--delete", "--grace-hours", "0", "--application-stopped"], targets, out=io.StringIO()
    )
    assert status == 0
    assert not store.path(workspace_id, young, Variant.ORIGINAL).exists()


@pytest.mark.asyncio
async def test_delete_against_rows_that_name_no_file_deletes_nothing(tmp_path) -> None:
    """A database not restored yet, or the wrong DATABASE_URL, names no file:
    every upload would look unreferenced, and the originals have no other
    copy."""

    store = _store(tmp_path)
    workspace_id = uuid4()
    photos = [_stored(store, workspace_id) for _ in range(3)]

    async def rows_of_an_empty_database():
        return []

    targets = [ReconcileTarget("photos", store.root, Variant, rows_of_an_empty_database)]
    out = io.StringIO()
    status = await reconcile_cli(["--delete"], targets, out=out)

    assert status == 2
    assert "refused to delete" in out.getvalue()
    assert "--database-names-no-file" in out.getvalue()
    assert "in agreement" not in out.getvalue()
    for photo in photos:
        assert store.path(workspace_id, photo, Variant.ORIGINAL).exists()

    # The operator says the empty database is right: the store is emptied.
    out = io.StringIO()
    status = await reconcile_cli(["--delete", "--database-names-no-file"], targets, out=out)
    assert status == 0
    assert "deleted: 6" in out.getvalue()
    assert not any(store.path(workspace_id, photo, Variant.ORIGINAL).exists() for photo in photos)


@pytest.mark.asyncio
async def test_a_store_that_is_normally_empty_is_cleaned_without_the_flag(tmp_path) -> None:
    photos = _store(tmp_path / "photos")
    archives = _store(tmp_path / "imports")
    workspace_id = uuid4()
    kept = _stored(photos, workspace_id)
    leftover = _stored(archives, workspace_id, (Variant.ORIGINAL,))

    async def photo_rows():
        return [StoredFileRef.of(workspace_id, kept, [Variant.ORIGINAL, Variant.THUMBNAIL])]

    async def no_rows():
        return []

    out = io.StringIO()
    status = await reconcile_cli(
        ["--delete"],
        [
            ReconcileTarget("photos", photos.root, Variant, photo_rows),
            ReconcileTarget("imports", archives.root, Variant, no_rows, may_name_no_file=True),
        ],
        out=out,
    )

    assert status == 0, out.getvalue()
    assert not archives.path(workspace_id, leftover, Variant.ORIGINAL).exists()
    assert photos.path(workspace_id, kept, Variant.ORIGINAL).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("archives_first", [True, False])
async def test_an_unrestored_database_empties_no_store_at_all(tmp_path, archives_first) -> None:
    # The photos show that this is not the store's database: an archive that
    # no row names may be one the right database still needs.
    photos = _store(tmp_path / "photos")
    archives = _store(tmp_path / "imports")
    workspace_id = uuid4()
    photo = _stored(photos, workspace_id)
    archive = _stored(archives, workspace_id, (Variant.ORIGINAL,))

    async def no_rows():
        return []

    targets = [
        ReconcileTarget("photos", photos.root, Variant, no_rows),
        ReconcileTarget("imports", archives.root, Variant, no_rows, may_name_no_file=True),
    ]
    out = io.StringIO()
    status = await reconcile_cli(
        ["--delete"], targets[::-1] if archives_first else targets, out=out
    )

    assert status == 2
    assert "deleted:" not in out.getvalue()
    assert photos.path(workspace_id, photo, Variant.ORIGINAL).exists()
    assert archives.path(workspace_id, archive, Variant.ORIGINAL).exists()
