"""Compare a file store's directory with the rows that name its files.

A ``DiskFileStore`` and its database drift apart in known ways: a process
killed between writing an upload and committing its row leaves bytes no row
names; a removal that failed after its commit leaves the same; a crash inside
an atomic write leaves a ``.tmp`` name; a restore of the database and of the
directory from different moments leaves rows whose file is gone, and files
no row owns. Nothing in the request path can see any of this.

``reconcile_file_store`` lists, for one store root laid out as
``<root>/<workspace id hex>/<file id hex>.<variant>``:

- ``unreferenced``: stored objects that no row names (or a variant the row
  does not have), older than the grace period;
- ``missing``: required variants of a row that are not on disk;
- ``stale_temporaries``: ``.<name>.<hex>.tmp``/``.part`` leftovers of an
  interrupted write, and files in the multipart spool, older than the grace;
- ``unrecognised``: anything else (other names, directories, symlinks). It is
  never deleted: the tool only removes what it knows it made.

The application supplies the rows (``StoredFileRef``: which variants a file
must and may have). Objects younger than ``grace`` are left out entirely: an
upload writes its bytes before its row commits, so a fresh object without a
row is normal for a moment.

``delete_orphans`` removes the unreferenced objects and stale temporaries of
a report, re-checking each path first. Rows with missing files are only
reported: deleting the row would destroy the record of a file a backup may
still hold.

``reconcile_cli`` is the operator command around both (dry run by default,
``--delete`` to remove). It is meant to be run by hand after a restore or
when the disk fills unexpectedly, not on a schedule in production.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import stat
import sys
import time
from collections.abc import AsyncIterable, Awaitable, Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import TextIO
from uuid import UUID

from .runtime_launcher import MULTIPART_SPOOL_NAME

DEFAULT_GRACE = timedelta(hours=1)

_HEX_ID = re.compile(r"[0-9a-f]{32}")
_TEMPORARY = re.compile(r"\..+\.[0-9a-f]{16}\.(?:tmp|part)")


@dataclass(frozen=True, slots=True)
class StoredFileRef:
    """A row that names a stored file: the variants it must have, and those it
    may have (an optional preview, a portrait square)."""

    workspace_id: UUID
    file_id: UUID
    required: frozenset[str]
    optional: frozenset[str] = frozenset()

    @classmethod
    def of(
        cls,
        workspace_id: UUID,
        file_id: UUID,
        required: Iterable[StrEnum | str],
        optional: Iterable[StrEnum | str] = (),
    ) -> StoredFileRef:
        return cls(
            workspace_id,
            file_id,
            frozenset(str(variant) for variant in required),
            frozenset(str(variant) for variant in optional),
        )


@dataclass(frozen=True, slots=True)
class MissingObject:
    workspace_id: UUID
    file_id: UUID
    variant: str
    path: Path


@dataclass(frozen=True)
class ReconcileReport:
    root: Path
    unreferenced: tuple[Path, ...] = ()
    missing: tuple[MissingObject, ...] = ()
    stale_temporaries: tuple[Path, ...] = ()
    unrecognised: tuple[Path, ...] = ()
    recent: int = 0
    referenced_rows: int = 0
    deleted: tuple[Path, ...] = ()

    @property
    def clean(self) -> bool:
        """Nothing to remove, nothing missing, nothing unknown."""

        return not (self.unreferenced or self.missing or self.stale_temporaries or self.unrecognised)


References = Iterable[StoredFileRef] | AsyncIterable[StoredFileRef]


@dataclass(frozen=True)
class _Listing:
    objects: dict[tuple[UUID, UUID, str], tuple[Path, float]]
    temporaries: list[tuple[Path, float]]
    unrecognised: list[Path]


def _scan(root: Path, variants: Collection[str], skip: Collection[str]) -> _Listing:
    objects: dict[tuple[UUID, UUID, str], tuple[Path, float]] = {}
    temporaries: list[tuple[Path, float]] = []
    unrecognised: list[Path] = []
    if not root.is_dir():
        return _Listing(objects, temporaries, unrecognised)
    with os.scandir(root) as top:
        entries = sorted(top, key=lambda entry: entry.name)
    for entry in entries:
        path = Path(entry.path)
        if entry.name in skip:
            continue
        if entry.name == MULTIPART_SPOOL_NAME and entry.is_dir(follow_symlinks=False):
            with os.scandir(path) as spool:
                for item in spool:
                    if item.is_file(follow_symlinks=False):
                        temporaries.append((Path(item.path), item.stat(follow_symlinks=False).st_mtime))
                    else:
                        unrecognised.append(Path(item.path))
            continue
        if not (_HEX_ID.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False)):
            unrecognised.append(path)
            continue
        workspace_id = UUID(hex=entry.name)
        with os.scandir(path) as directory:
            items = sorted(directory, key=lambda item: item.name)
        for item in items:
            item_path = Path(item.path)
            if not item.is_file(follow_symlinks=False):
                unrecognised.append(item_path)
                continue
            mtime = item.stat(follow_symlinks=False).st_mtime
            if _TEMPORARY.fullmatch(item.name):
                temporaries.append((item_path, mtime))
                continue
            stem, dot, variant = item.name.partition(".")
            if not (dot and _HEX_ID.fullmatch(stem) and variant in variants):
                unrecognised.append(item_path)
                continue
            objects[(workspace_id, UUID(hex=stem), variant)] = (item_path, mtime)
    return _Listing(objects, temporaries, unrecognised)


async def _collect(references: References) -> list[StoredFileRef]:
    if isinstance(references, AsyncIterable):
        return [reference async for reference in references]
    return list(references)


def _is_regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


async def reconcile_file_store(
    root: str | os.PathLike[str],
    variants: Iterable[StrEnum | str],
    references: References | Callable[[], Awaitable[References]],
    *,
    grace: timedelta = DEFAULT_GRACE,
    skip: Collection[str] = (),
    now: float | None = None,
) -> ReconcileReport:
    """List what the store at ``root`` and the rows disagree about.

    The directory is scanned before the rows are read, so a file whose row
    commits during the scan is still matched; ``references`` may be a
    zero-argument coroutine function to read them only then. ``skip`` names
    top-level entries that are not this store's (another store sharing the
    directory). Nothing is changed.
    """

    root_path = Path(root)
    variant_names = frozenset(str(variant) for variant in variants)
    listing = _scan(root_path, variant_names, frozenset(skip))
    if callable(references):
        references = await references()
    rows = await _collect(references)
    cutoff = (time.time() if now is None else now) - grace.total_seconds()

    allowed: dict[tuple[UUID, UUID], frozenset[str]] = {}
    missing: list[MissingObject] = []
    for row in rows:
        key = (row.workspace_id, row.file_id)
        allowed[key] = allowed.get(key, frozenset()) | row.required | row.optional
        for variant in sorted(row.required):
            if (row.workspace_id, row.file_id, variant) in listing.objects:
                continue
            path = root_path / row.workspace_id.hex / f"{row.file_id.hex}.{variant}"
            # Written after the scan passed its directory: there now.
            if not _is_regular(path):
                missing.append(MissingObject(row.workspace_id, row.file_id, variant, path))

    unreferenced: list[Path] = []
    recent = 0
    for (workspace_id, file_id, variant), (path, mtime) in listing.objects.items():
        if variant in allowed.get((workspace_id, file_id), frozenset()):
            continue
        if mtime > cutoff:
            recent += 1
        else:
            unreferenced.append(path)
    stale: list[Path] = []
    for path, mtime in listing.temporaries:
        if mtime > cutoff:
            recent += 1
        else:
            stale.append(path)
    return ReconcileReport(
        root=root_path,
        unreferenced=tuple(sorted(unreferenced)),
        missing=tuple(missing),
        stale_temporaries=tuple(sorted(stale)),
        unrecognised=tuple(sorted(listing.unrecognised)),
        recent=recent,
        referenced_rows=len(rows),
    )


def delete_orphans(
    report: ReconcileReport, *, grace: timedelta = DEFAULT_GRACE, now: float | None = None
) -> ReconcileReport:
    """Remove the report's unreferenced objects and stale temporaries.

    Each path is checked again first: it must still be a regular file (a
    symlink or directory put there since is left alone) and still older than
    ``grace``. Returns the report with ``deleted`` filled in.
    """

    cutoff = (time.time() if now is None else now) - grace.total_seconds()
    deleted: list[Path] = []
    for path in (*report.unreferenced, *report.stale_temporaries):
        try:
            status = os.lstat(path)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(status.st_mode) or status.st_mtime > cutoff:
            continue
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
            deleted.append(path)
    return replace(report, deleted=tuple(deleted))


@dataclass(frozen=True)
class ReconcileTarget:
    """One store for ``reconcile_cli``: its root, its variants, its rows.

    ``may_name_no_file``: a store whose rows normally name no file at all,
    such as import archives that go once their import is done. ``--delete``
    then empties it without ``--database-names-no-file``, unless another
    store of the same run shows that the database is not theirs.
    """

    name: str
    root: str | os.PathLike[str]
    variants: Iterable[StrEnum | str]
    references: Callable[[], Awaitable[References]]
    skip: Collection[str] = ()
    may_name_no_file: bool = False


def _print_paths(out: TextIO, title: str, paths: Sequence[object], limit: int) -> None:
    if not paths:
        return
    print(f"  {title}: {len(paths)}", file=out)
    for item in paths[:limit]:
        print(f"    {item}", file=out)
    if len(paths) > limit:
        print(f"    … {len(paths) - limit} more", file=out)


async def reconcile_cli(
    argv: Sequence[str] | None,
    targets: Sequence[ReconcileTarget],
    *,
    out: TextIO | None = None,
) -> int:
    """The operator command: report every target, ``--delete`` removes what
    ``delete_orphans`` may. Exit status 0 when every store agrees with its
    rows (after deleting, if asked), 1 when something is left to look at.

    ``--delete`` against rows that name no file while the store holds some
    deletes nothing and exits 2: that is a database not restored yet or the
    wrong ``DATABASE_URL`` far more often than a store to empty, and the
    originals have no other copy. ``--database-names-no-file`` says the
    empty database is right. A target with ``may_name_no_file`` is not refused
    for its own rows; it is when another target is, since what no row of the
    wrong database names may be named by the right one."""

    parser = argparse.ArgumentParser(
        description="Compare stored files with the database rows that name them.",
    )
    parser.add_argument(
        "--delete",
        action="store_true",
        help="remove unreferenced files and stale temporaries (default: report only)",
    )
    parser.add_argument(
        "--grace-hours",
        type=float,
        default=DEFAULT_GRACE.total_seconds() / 3600,
        help=(
            "leave files younger than this alone (default: 1); with --delete, less "
            "than 1 needs --application-stopped: a running application writes an "
            "upload's bytes before its row commits"
        ),
    )
    parser.add_argument(
        "--application-stopped",
        action="store_true",
        help="the application is stopped, so no upload is between its write and its commit",
    )
    parser.add_argument(
        "--database-names-no-file",
        action="store_true",
        help=(
            "with --delete: the rows naming no file is right, so a non-empty store "
            "may be emptied (without it such a run deletes nothing)"
        ),
    )
    parser.add_argument("--limit", type=int, default=50, help="paths listed per category")
    args = parser.parse_args(argv)
    if args.grace_hours < 0:
        parser.error("--grace-hours must not be negative")
    if args.delete and args.grace_hours < DEFAULT_GRACE.total_seconds() / 3600:
        if not args.application_stopped:
            parser.error(
                "--delete with --grace-hours below 1 removes uploads that are still "
                "committing; stop the application and add --application-stopped"
            )
    out = out or sys.stdout
    grace = timedelta(hours=args.grace_hours)
    status = 0
    # Every store is read before any is touched: one that looks like it is
    # beside the wrong database keeps the others from being emptied too.
    reports = [
        await reconcile_file_store(
            target.root, target.variants, target.references, grace=grace, skip=target.skip
        )
        for target in targets
    ]
    unnamed = [
        args.delete
        and report.referenced_rows == 0
        and bool(report.unreferenced)
        and not args.database_names_no_file
        for report in reports
    ]
    wrong_database = any(
        nothing_named and not target.may_name_no_file
        for target, nothing_named in zip(targets, unnamed, strict=True)
    )
    for target, report, nothing_named in zip(targets, reports, unnamed, strict=True):
        refused = nothing_named and wrong_database
        if args.delete and not refused:
            report = delete_orphans(report, grace=grace)
        print(
            f"{target.name} ({report.root}): {report.referenced_rows} rows, "
            f"{report.recent} recent files left alone",
            file=out,
        )
        _print_paths(out, "unreferenced files", report.unreferenced, args.limit)
        _print_paths(out, "stale temporary files", report.stale_temporaries, args.limit)
        _print_paths(
            out,
            "rows whose file is missing",
            [f"{item.path} (workspace {item.workspace_id}, file {item.file_id})" for item in report.missing],
            args.limit,
        )
        _print_paths(out, "unrecognised entries (never deleted)", report.unrecognised, args.limit)
        if refused:
            print(
                f"  refused to delete: the rows name no file but the store holds "
                f"{len(report.unreferenced)}. Check DATABASE_URL and that the database "
                "is restored; if it is right that no row names a file, run again "
                "with --database-names-no-file. Nothing was deleted.",
                file=out,
            )
            status = 2
            continue
        if args.delete:
            print(f"  deleted: {len(report.deleted)}", file=out)
        removable = {*report.unreferenced, *report.stale_temporaries}
        left = removable - set(report.deleted) if args.delete else removable
        if left or report.missing or report.unrecognised:
            status = max(status, 1)
        else:
            print("  in agreement", file=out)
    return status


__all__ = [
    "DEFAULT_GRACE",
    "MissingObject",
    "ReconcileReport",
    "ReconcileTarget",
    "StoredFileRef",
    "delete_orphans",
    "reconcile_cli",
    "reconcile_file_store",
]
