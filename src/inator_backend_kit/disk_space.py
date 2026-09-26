"""Free-disk-space guard for file-backed stores.

An application that writes files (replay chunks, uploaded documents) gets no
warning before its disk is full: the write dies with ``ENOSPC``, the caller
loops on retry, and ``/api/ready`` stays green because the database still
answers.  This module gives such a store one question to ask before each
write and one readiness contribution to register:

* :meth:`DiskSpaceGuard.check` raises :class:`InsufficientStorageError`
  (HTTP 507 through the application's error catalog) while the free space on
  the store's filesystem is below a reserve;
* :meth:`DiskSpaceGuard.readiness_check` makes ``/api/ready`` answer 503 with
  a reason for the same condition, so a deploy fails its smoke instead of
  going live on a full disk, while the running instance keeps serving reads.

The process starts regardless of free space: refusing to start would take
the reads down as well and would not free a byte.  Free space is measured on
every call, so freeing space is enough to recover.

The reserve comes from ``DISK_RESERVE_BYTES`` through
:func:`disk_reserve_bytes_from_env`, 512 MiB unless the operator says
otherwise.  Free space is ``f_bavail * f_frsize`` of ``statvfs`` on the store
directory: the blocks an unprivileged writer can actually use, which is less
than ``f_bfree`` on filesystems that keep blocks back for root.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Mapping
from typing import Protocol

from .errors import InsufficientStorageError, _validate_error_code
from .readiness import NotReady


LOGGER = logging.getLogger(__name__)

MiB = 1024 * 1024
DEFAULT_DISK_RESERVE_BYTES = 512 * MiB
DISK_RESERVE_BYTES_ENV = "DISK_RESERVE_BYTES"

INSUFFICIENT_STORAGE = "insufficient_storage"
"""Default public error code; register it with ``ErrorKind.INSUFFICIENT_STORAGE``."""

INSUFFICIENT_STORAGE_MESSAGE = "Not enough free disk space to store this write"

_PLAIN_BYTES = re.compile(r"[0-9]+")


class FilesystemStats(Protocol):
    """The two ``os.statvfs`` fields the guard reads."""

    @property
    def f_bavail(self) -> int: ...

    @property
    def f_frsize(self) -> int: ...


StatvfsFn = Callable[[str], FilesystemStats]
"""``os.statvfs`` or a stand-in with the same two result fields."""


def _validate_directory(directory: str | os.PathLike[str]) -> str:
    path = os.fspath(directory)
    if not isinstance(path, str):
        raise TypeError("DiskSpaceGuard directory must be a str path")
    if not path:
        raise ValueError("DiskSpaceGuard directory must not be empty")
    return path


def _validate_reserve_bytes(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("reserve_bytes must be an integer number of bytes")
    if value < 0:
        raise ValueError("reserve_bytes must not be negative")
    return value


class DiskSpaceGuard:
    """Refuse writes to one directory while its filesystem is below a reserve.

    ``statvfs`` is injectable so tests drive the guard with a fake filesystem
    instead of patching :mod:`os`; production code passes nothing and gets
    :func:`os.statvfs`.  The public error code defaults to
    :data:`INSUFFICIENT_STORAGE`; an application with several stores may give
    each its own namespaced code and catalog entry.
    """

    def __init__(
        self,
        directory: str | os.PathLike[str],
        reserve_bytes: int = DEFAULT_DISK_RESERVE_BYTES,
        *,
        statvfs: StatvfsFn = os.statvfs,
        error_code: str = INSUFFICIENT_STORAGE,
    ) -> None:
        self._directory = _validate_directory(directory)
        self._reserve_bytes = _validate_reserve_bytes(reserve_bytes)
        if not callable(statvfs):
            raise TypeError("statvfs must be callable")
        self._statvfs = statvfs
        self._error_code = _validate_error_code(error_code)

    @property
    def directory(self) -> str:
        return self._directory

    @property
    def reserve_bytes(self) -> int:
        return self._reserve_bytes

    @property
    def error_code(self) -> str:
        return self._error_code

    def free_bytes(self) -> int:
        """Bytes an unprivileged writer can still put on the store's filesystem.

        Raises ``OSError`` when the directory cannot be inspected (for example
        it does not exist); that is a deployment fault, not a full disk.
        """

        stats = self._statvfs(self._directory)
        return int(stats.f_bavail) * int(stats.f_frsize)

    def _below_reserve(self) -> tuple[bool, int]:
        free = self.free_bytes()
        return free < self._reserve_bytes, free

    def check(self) -> None:
        """Raise :class:`InsufficientStorageError` while below the reserve.

        Call it immediately before each write.  Every refusal is logged with
        the directory and the two numbers; the error itself carries neither.
        """

        below, free = self._below_reserve()
        if not below:
            return
        LOGGER.warning(
            "Refusing a write: free disk space is below the reserve "
            "directory=%s free_bytes=%d reserve_bytes=%d",
            self._directory,
            free,
            self._reserve_bytes,
        )
        raise InsufficientStorageError(self._error_code, INSUFFICIENT_STORAGE_MESSAGE)

    async def readiness_check(self, _db: object = None) -> NotReady | None:
        """Readiness contribution for ``setup_inator_app(readiness_checks=...)``.

        The database session the endpoint passes is ignored.  An ``OSError``
        from the filesystem propagates, which the endpoint answers with the
        opaque 503.
        """

        below, _free = self._below_reserve()
        if not below:
            return None
        return NotReady(
            f"{self._error_code}: free disk space is below the configured reserve"
        )


def disk_reserve_bytes_from_env(
    environ: Mapping[str, str] | None = None,
    *,
    name: str = DISK_RESERVE_BYTES_ENV,
    default: int = DEFAULT_DISK_RESERVE_BYTES,
) -> int:
    """Read the reserve as a plain, non-negative number of bytes.

    Unset means ``default``.  Anything else (a unit suffix, whitespace, an
    empty string) stops the process with an error naming the variable, in
    line with the deployment configuration contract.
    """

    source = os.environ if environ is None else environ
    raw = source.get(name)
    if raw is None:
        return _validate_reserve_bytes(default)
    if not isinstance(raw, str) or _PLAIN_BYTES.fullmatch(raw) is None:
        raise RuntimeError(
            f"{name} must be a non-negative integer number of bytes, "
            f"for example {DEFAULT_DISK_RESERVE_BYTES} for 512 MiB"
        )
    return int(raw)


__all__ = [
    "DEFAULT_DISK_RESERVE_BYTES",
    "DISK_RESERVE_BYTES_ENV",
    "INSUFFICIENT_STORAGE",
    "INSUFFICIENT_STORAGE_MESSAGE",
    "DiskSpaceGuard",
    "FilesystemStats",
    "StatvfsFn",
    "disk_reserve_bytes_from_env",
]
