"""Release-gate probe: the API's identity can use a freshly created file store.

``python -m inator_backend_kit.storage_probe --root <store> --hold-ready-file <path>``

The release-test Compose file starts this through the application's runtime
launcher (:mod:`inator_backend_kit.runtime_launcher`) on a new root-owned
volume, the way the first deploy finds a bind-mount directory Docker has
just created. It proves the launcher handed the mount over and dropped every
privilege: the process runs as the app identity (10001:10001 unless
``--uid``/``--gid`` say otherwise) with no capabilities, stores, reads and
removes a file through :class:`~inator_backend_kit.file_storage.DiskFileStore`,
and spools a temporary file where uploads are spooled. Then it writes the
ready file and holds, so the gate's checks (which wait for it to be healthy)
run while it is up. It opens no database.
"""

from __future__ import annotations

import argparse
import os
import tempfile
import time
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from .file_storage import DiskFileStore
from .runtime_launcher import APP_GID, APP_UID


class _ProbeVariant(StrEnum):
    ORIGINAL = "orig"


def _capabilities() -> dict[str, int]:
    status = {}
    for line in Path("/proc/self/status").read_text().splitlines():
        name, _, value = line.partition(":")
        if name in {"CapEff", "CapPrm", "CapAmb"}:
            status[name] = int(value.strip(), 16)
    return status


def probe(root: Path, *, uid: int = APP_UID, gid: int = APP_GID) -> None:
    """Fail (``SystemExit``) unless this process can use the store at ``root``
    as ``uid:gid`` without capabilities, with uploads spooled on it."""

    if (os.geteuid(), os.getegid()) != (uid, gid):
        raise SystemExit(
            f"storage probe runs as {os.geteuid()}:{os.getegid()}, not {uid}:{gid}"
        )
    capabilities = _capabilities()
    if any(capabilities.values()):
        raise SystemExit(f"storage probe still holds capabilities: {capabilities}")
    if not os.environ.get("TMPDIR", "").startswith(f"{root}/"):
        raise SystemExit("uploads would not spool on the file store")
    with tempfile.TemporaryFile() as spooled:
        spooled.write(b"spool")

    store = DiskFileStore(root, variants=_ProbeVariant)
    store.check_free_space()
    workspace_id, file_id = uuid4(), uuid4()
    store.write(workspace_id, file_id, {_ProbeVariant.ORIGINAL: b"probe"})
    if store.read(workspace_id, file_id, _ProbeVariant.ORIGINAL) != b"probe":
        raise SystemExit("the file store did not read back what it wrote")
    store.remove(workspace_id, file_id)
    if store.read(workspace_id, file_id, _ProbeVariant.ORIGINAL) is not None:
        raise SystemExit("the file store did not remove the file")
    print(f"Storage probe passed on {root} as {uid}:{gid} without capabilities", flush=True)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m inator_backend_kit.storage_probe")
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--hold-ready-file", required=True, type=Path)
    parser.add_argument("--uid", type=int, default=APP_UID)
    parser.add_argument("--gid", type=int, default=APP_GID)
    args = parser.parse_args(argv)
    probe(args.root, uid=args.uid, gid=args.gid)
    args.hold_ready_file.write_text("ready\n")
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()


__all__ = ["main", "probe"]
