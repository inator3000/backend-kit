"""Hand a file store's bind mount to the app identity, then exec the command as it.

Docker creates a missing bind-mount source as ``root:root 0755``, which is
what the first deploy finds: the non-root API could not write its files
there. Compose therefore starts the application's launcher as root with only
``CHOWN``, ``DAC_OVERRIDE``, ``SETUID`` and ``SETGID``. For a command that
needs the store (the API, the storage probe; not the migration commands,
which never touch files) :func:`launch` hands the mount, and anything a root
process ever left in it, to the app identity with
:func:`~inator_backend_kit.runtime_security.prepare_fd_pinned_ownership` (no
symlinks, no nested mounts, no hard links, no special files), prepares the
multipart spool, then drops to the app identity with every capability gone
and no-new-privileges set
(:func:`~inator_backend_kit.runtime_security.drop_runtime_identity`), and
execs the command. Started without root (the image's default user), it only
verifies that identity and drops nothing.

The application keeps a short launcher script run with ``python -I -S``: it
adds its virtualenv's ``site-packages`` explicitly (so nothing from the
current directory, the environment or a ``.pth`` file is imported while the
process is still root), then calls :func:`launch` with its storage root.

Extracted from familyinator3000, thinginator3000 and cookinator3000, whose
launchers differed only in the storage path and name.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final, NoReturn

from .runtime_security import drop_runtime_identity, prepare_fd_pinned_ownership

APP_UID: Final = 10001
APP_GID: Final = 10001
# Starlette spools uploads above 1 MiB to TMPDIR: on the store's filesystem
# instead of the small memory-backed /tmp. CPython's temporary files there
# have no name (O_TMPFILE, or unlinked at once), so nothing stays behind.
MULTIPART_SPOOL_NAME: Final = ".multipart-spool"
# The release-gate probes that run on the store (this kit's and an
# application's own ``scripts.storage_probe``).
STORAGE_PROBE_MODULES: Final = frozenset({"inator_backend_kit.storage_probe", "scripts.storage_probe"})
API_MODULE: Final = "scripts.entrypoint"
# Entrypoint flags of the one-shot database commands, which never touch files.
DATABASE_ONLY_FLAGS: Final = frozenset({"--migrate-only", "--migration-preflight"})


class UnsafeRuntimeStorage(RuntimeError):
    """The ownership handoff found something it refuses to hand over."""


def command_needs_storage(argv: Sequence[str]) -> bool:
    """Whether ``argv`` (``python -m <module> ...``) needs the file store: the
    API (``-m scripts.entrypoint`` without a database-only flag) and the
    storage probe do; the migration commands and anything else do not."""

    if len(argv) < 3 or argv[1] != "-m":
        return False
    if argv[2] in STORAGE_PROBE_MODULES:
        return True
    if argv[2] != API_MODULE:
        return False
    return DATABASE_ONLY_FLAGS.isdisjoint(argv)


def launch(
    command: Sequence[str],
    *,
    storage_root: str | os.PathLike[str],
    storage_name: str,
    uid: int = APP_UID,
    gid: int = APP_GID,
    needs_storage: Callable[[Sequence[str]], bool] = command_needs_storage,
) -> NoReturn:
    """Prepare the store when ``command`` needs it, drop to ``uid:gid`` and
    exec ``command`` (its first item is the program). ``storage_name`` names
    the store in the handoff's messages."""

    command = list(command)
    if not command:
        raise SystemExit("runtime launcher requires a command")
    root = Path(storage_root)
    store_needed = needs_storage(command)
    if store_needed and os.geteuid() == 0:
        directories, files = prepare_fd_pinned_ownership(
            root,
            target_uid=uid,
            target_gid=gid,
            storage_name=storage_name,
            error_factory=UnsafeRuntimeStorage,
        )
        print(
            f"Prepared {storage_name} ownership for {directories} directories and {files} files",
            flush=True,
        )
    drop_runtime_identity(uid, gid, error_factory=RuntimeError)
    if store_needed:
        spool = root / MULTIPART_SPOOL_NAME
        spool.mkdir(mode=0o700, exist_ok=True)
        os.environ["TMPDIR"] = os.fspath(spool)
    os.environ["HOME"] = "/nonexistent"
    os.execvpe(command[0], command, os.environ)


__all__ = [
    "APP_GID",
    "APP_UID",
    "MULTIPART_SPOOL_NAME",
    "UnsafeRuntimeStorage",
    "command_needs_storage",
    "launch",
]
