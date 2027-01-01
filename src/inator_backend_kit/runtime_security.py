"""Linux runtime-storage and privilege-drop security primitives.

Applications keep command selection, storage paths, product error types, and
special-purpose directory setup.  This module owns the security-sensitive
mechanics that must not drift between privileged container launchers:

* mount-boundary checks based on ``/proc/self/mountinfo``;
* descriptor-pinned, race-detecting ownership handoff for regular trees; and
* a verified UID/GID/capability/no-new-privileges transition.

The operating-system operations are explicit dependency objects.  Production
uses the system factories while behavior tests and non-standard runtimes can
provide bounded substitutes without patching process-global modules.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
import ctypes
from dataclasses import dataclass
import errno
import os
from pathlib import Path
import stat
from typing import Final, NoReturn


RuntimeSecurityErrorFactory = Callable[[str], Exception]
MountinfoReader = Callable[[], str]
SecurityStatusReader = Callable[[], Mapping[str, int]]
PrctlCall = Callable[[int, int, int, int, int], int]

_NO_NEW_PRIVS: Final = 38
_CAPABILITY_FIELDS: Final = ("CapEff", "CapPrm", "CapInh", "CapAmb")
_SECURITY_STATUS_FIELDS: Final = (*_CAPABILITY_FIELDS, "NoNewPrivs")
_MOUNTINFO_ESCAPES: Final = (
    ("\\040", " "),
    ("\\011", "\t"),
    ("\\012", "\n"),
    ("\\134", "\\"),
)


class RuntimeSecurityError(RuntimeError):
    """A fail-closed runtime storage or identity check failed."""


@dataclass(frozen=True, slots=True)
class RuntimeFilesystemOperations:
    """Filesystem calls used by :func:`prepare_fd_pinned_ownership`."""

    abspath: Callable[[str], str]
    lstat: Callable[..., os.stat_result]
    listdir: Callable[[int], list[str]]
    stat: Callable[..., os.stat_result]
    open: Callable[..., int]
    fstat: Callable[[int], os.stat_result]
    fchown: Callable[[int, int, int], None]
    close: Callable[[int], None]
    realpath: Callable[[str], str] = os.path.realpath


@dataclass(frozen=True, slots=True)
class RuntimeIdentityOperations:
    """Process calls used by :func:`drop_runtime_identity`."""

    geteuid: Callable[[], int]
    getegid: Callable[[], int]
    getgroups: Callable[[], list[int]]
    setgroups: Callable[[list[int]], None]
    setgid: Callable[[int], None]
    setuid: Callable[[int], None]
    set_no_new_privileges: Callable[[], None]
    read_security_status: SecurityStatusReader


def _fail(
    error_factory: RuntimeSecurityErrorFactory,
    message: str,
) -> NoReturn:
    raise error_factory(message)


def system_runtime_filesystem_operations() -> RuntimeFilesystemOperations:
    """Return the current platform's descriptor-oriented filesystem calls."""

    try:
        fchown = os.fchown
    except AttributeError as exc:  # pragma: no cover - non-POSIX portability guard
        raise RuntimeSecurityError(
            "descriptor ownership operations are unavailable"
        ) from exc
    return RuntimeFilesystemOperations(
        abspath=os.path.abspath,
        realpath=os.path.realpath,
        lstat=os.lstat,
        listdir=os.listdir,
        stat=os.stat,
        open=os.open,
        fstat=os.fstat,
        fchown=fchown,
        close=os.close,
    )


def _read_mountinfo() -> str:
    return Path("/proc/self/mountinfo").read_text(encoding="utf-8")


def _read_process_status() -> str:
    return Path("/proc/self/status").read_text(encoding="utf-8")


def _unescape_mountinfo_path(value: str) -> str:
    # Keep the kernel escape order: decoding ``\\134`` first would turn an
    # escaped literal ``\\040`` into a space instead of a literal sequence.
    for encoded, decoded in _MOUNTINFO_ESCAPES:
        value = value.replace(encoded, decoded)
    return value


def mountinfo_has_nested_mount(
    root: str | os.PathLike[str],
    payload: str,
    *,
    storage_name: str = "runtime storage",
    error_factory: RuntimeSecurityErrorFactory = RuntimeSecurityError,
) -> bool:
    """Return whether mountinfo contains a mount strictly below ``root``.

    The root mount itself is allowed.  Malformed mountinfo fails closed because
    silently skipping a line could hide a same-device bind mount from the
    descriptor walk.
    """

    root_text = os.fspath(root).rstrip("/") or "/"
    prefix = "/" if root_text == "/" else root_text + "/"
    saw_record = False
    for line in payload.splitlines():
        fields = line.split()
        try:
            separator_index = fields.index("-")
        except ValueError:
            separator_index = -1
        if separator_index < 6 or len(fields) < separator_index + 4:
            _fail(
                error_factory,
                f"could not validate {storage_name} mount boundaries",
            )
        saw_record = True
        mount_point = _unescape_mountinfo_path(fields[4])
        if mount_point != root_text and mount_point.startswith(prefix):
            return True
    if not saw_record:
        _fail(
            error_factory,
            f"could not validate {storage_name} mount boundaries",
        )
    return False


def _directory_flags() -> int:
    return (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )


def _file_flags() -> int:
    return (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )


def _validate_storage_stat(
    item_stat: os.stat_result,
    *,
    root_device: int,
    storage_name: str,
    display_kind: str,
    error_factory: RuntimeSecurityErrorFactory,
) -> None:
    if item_stat.st_dev != root_device:
        _fail(
            error_factory,
            f"{storage_name} contains a nested mount at {display_kind}",
        )
    if stat.S_ISLNK(item_stat.st_mode):
        _fail(error_factory, f"{storage_name} contains a symlink at {display_kind}")
    if stat.S_ISREG(item_stat.st_mode):
        if item_stat.st_nlink != 1:
            _fail(
                error_factory,
                f"{storage_name} contains a hard-linked file at {display_kind}",
            )
        return
    if stat.S_ISDIR(item_stat.st_mode):
        return
    _fail(error_factory, f"{storage_name} contains a special file at {display_kind}")


def _changed(
    storage_name: str,
    error_factory: RuntimeSecurityErrorFactory,
) -> NoReturn:
    _fail(error_factory, f"{storage_name} changed during ownership handoff")


def _stat_entry(
    name: str,
    directory_fd: int,
    *,
    operations: RuntimeFilesystemOperations,
    storage_name: str,
    error_factory: RuntimeSecurityErrorFactory,
) -> os.stat_result:
    try:
        return operations.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ELOOP, errno.ENOTDIR}:
            raise error_factory(
                f"{storage_name} changed during ownership handoff"
            ) from exc
        raise


def _prepare_directory(
    directory_fd: int,
    *,
    root_device: int,
    target_uid: int,
    target_gid: int,
    storage_name: str,
    error_factory: RuntimeSecurityErrorFactory,
    operations: RuntimeFilesystemOperations,
    is_root: bool = False,
) -> tuple[int, int]:
    opened_directory = operations.fstat(directory_fd)
    _validate_storage_stat(
        opened_directory,
        root_device=root_device,
        storage_name=storage_name,
        display_kind="an opened directory",
        error_factory=error_factory,
    )
    if not stat.S_ISDIR(opened_directory.st_mode):
        _changed(storage_name, error_factory)

    names = sorted(operations.listdir(directory_fd))
    if is_root and not {
        "compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml"
    }.isdisjoint(names):
        _fail(error_factory, f"{storage_name} looks like a Compose project; mount a dedicated directory")
    directories = 1
    files = 0
    for name in names:
        before = _stat_entry(
            name,
            directory_fd,
            operations=operations,
            storage_name=storage_name,
            error_factory=error_factory,
        )
        _validate_storage_stat(
            before,
            root_device=root_device,
            storage_name=storage_name,
            display_kind="an entry",
            error_factory=error_factory,
        )
        flags = _directory_flags() if stat.S_ISDIR(before.st_mode) else _file_flags()
        try:
            child_fd = operations.open(name, flags, dir_fd=directory_fd)
        except OSError as exc:
            if exc.errno in {errno.ENOENT, errno.ELOOP, errno.ENOTDIR}:
                raise error_factory(
                    f"{storage_name} changed during ownership handoff"
                ) from exc
            raise

        try:
            current = operations.fstat(child_fd)
            _validate_storage_stat(
                current,
                root_device=root_device,
                storage_name=storage_name,
                display_kind="an opened entry",
                error_factory=error_factory,
            )
            identity = (current.st_dev, current.st_ino)
            if identity != (before.st_dev, before.st_ino):
                _changed(storage_name, error_factory)

            if stat.S_ISDIR(current.st_mode):
                child_directories, child_files = _prepare_directory(
                    child_fd,
                    root_device=root_device,
                    target_uid=target_uid,
                    target_gid=target_gid,
                    storage_name=storage_name,
                    error_factory=error_factory,
                    operations=operations,
                )
                directories += child_directories
                files += child_files
            else:
                files += 1

            if (current.st_uid, current.st_gid) != (target_uid, target_gid):
                operations.fchown(child_fd, target_uid, target_gid)

            after_open = operations.fstat(child_fd)
            _validate_storage_stat(
                after_open,
                root_device=root_device,
                storage_name=storage_name,
                display_kind="an opened entry",
                error_factory=error_factory,
            )
            if (after_open.st_dev, after_open.st_ino) != identity:
                _changed(storage_name, error_factory)

            after_path = _stat_entry(
                name,
                directory_fd,
                operations=operations,
                storage_name=storage_name,
                error_factory=error_factory,
            )
            _validate_storage_stat(
                after_path,
                root_device=root_device,
                storage_name=storage_name,
                display_kind="an entry",
                error_factory=error_factory,
            )
            if (after_path.st_dev, after_path.st_ino) != identity:
                _changed(storage_name, error_factory)
        finally:
            operations.close(child_fd)

    if sorted(operations.listdir(directory_fd)) != names:
        _changed(storage_name, error_factory)

    directory_stat = operations.fstat(directory_fd)
    _validate_storage_stat(
        directory_stat,
        root_device=root_device,
        storage_name=storage_name,
        display_kind="an opened directory",
        error_factory=error_factory,
    )
    if (directory_stat.st_dev, directory_stat.st_ino) != (
        opened_directory.st_dev,
        opened_directory.st_ino,
    ):
        _changed(storage_name, error_factory)
    if (directory_stat.st_uid, directory_stat.st_gid) != (target_uid, target_gid):
        operations.fchown(directory_fd, target_uid, target_gid)
    return directories, files


def _validated_mountinfo(
    absolute: Path,
    *,
    mountinfo_reader: MountinfoReader,
    storage_name: str,
    error_factory: RuntimeSecurityErrorFactory,
) -> None:
    try:
        payload = mountinfo_reader()
    except OSError as exc:
        raise error_factory(
            f"could not validate {storage_name} mount boundaries"
        ) from exc
    if mountinfo_has_nested_mount(
        absolute,
        payload,
        storage_name=storage_name,
        error_factory=error_factory,
    ):
        _fail(error_factory, f"{storage_name} contains a nested mount")


def _canonical_root_path(
    absolute: Path,
    *,
    operations: RuntimeFilesystemOperations,
    storage_name: str,
    error_factory: RuntimeSecurityErrorFactory,
) -> Path:
    try:
        canonical = Path(operations.realpath(os.fspath(absolute)))
    except OSError as exc:
        raise error_factory(f"{storage_name} root is unavailable") from exc
    if canonical != absolute:
        _fail(
            error_factory,
            f"{storage_name} root path contains a symlinked component",
        )
    return canonical


def _canonical_root_path_from_fd(
    root_fd: int,
    *,
    expected: Path,
    operations: RuntimeFilesystemOperations,
    storage_name: str,
    error_factory: RuntimeSecurityErrorFactory,
) -> Path:
    try:
        canonical = Path(operations.realpath(f"/proc/self/fd/{root_fd}"))
    except OSError as exc:
        raise error_factory(
            f"{storage_name} root changed during ownership handoff"
        ) from exc
    if canonical != expected:
        _changed(storage_name, error_factory)
    return canonical


def prepare_fd_pinned_ownership(
    root: str | os.PathLike[str],
    *,
    target_uid: int,
    target_gid: int,
    storage_name: str = "runtime storage",
    mountinfo_reader: MountinfoReader | None = None,
    error_factory: RuntimeSecurityErrorFactory = RuntimeSecurityError,
    operations: RuntimeFilesystemOperations | None = None,
) -> tuple[int, int]:
    """Safely hand a regular directory tree to ``target_uid:target_gid``.

    Only directories and singly-linked regular files on the root device are
    accepted.  Entries are opened relative to pinned directory descriptors and
    their device/inode identities are checked before and after ownership
    changes.  Directory membership and mountinfo are checked at both ends of
    the traversal so observed concurrent replacements fail closed. A standard
    Compose file at the root indicates a mis-mounted project, not a store.

    The returned pair is ``(directory_count, regular_file_count)`` and includes
    the root directory.
    """

    if target_uid < 0 or target_gid < 0:
        raise ValueError("target UID and GID must be non-negative")
    if not storage_name:
        raise ValueError("storage_name must not be empty")

    operations = operations or system_runtime_filesystem_operations()
    mountinfo_reader = mountinfo_reader or _read_mountinfo
    absolute = Path(operations.abspath(os.fspath(root)))
    canonical_root = _canonical_root_path(
        absolute,
        operations=operations,
        storage_name=storage_name,
        error_factory=error_factory,
    )

    try:
        root_stat = operations.lstat(absolute)
    except OSError as exc:
        raise error_factory(f"{storage_name} root is unavailable") from exc
    _validate_storage_stat(
        root_stat,
        root_device=root_stat.st_dev,
        storage_name=storage_name,
        display_kind="the root",
        error_factory=error_factory,
    )
    if not stat.S_ISDIR(root_stat.st_mode):
        _fail(error_factory, f"{storage_name} root is not a directory")

    try:
        root_fd = operations.open(absolute, _directory_flags())
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ELOOP, errno.ENOTDIR}:
            raise error_factory(
                f"{storage_name} root changed during ownership handoff"
            ) from exc
        raise

    try:
        opened = operations.fstat(root_fd)
        _validate_storage_stat(
            opened,
            root_device=root_stat.st_dev,
            storage_name=storage_name,
            display_kind="the opened root",
            error_factory=error_factory,
        )
        identity = (opened.st_dev, opened.st_ino)
        if identity != (root_stat.st_dev, root_stat.st_ino):
            _fail(
                error_factory,
                f"{storage_name} root changed during ownership handoff",
            )
        pinned_root = _canonical_root_path_from_fd(
            root_fd,
            expected=canonical_root,
            operations=operations,
            storage_name=storage_name,
            error_factory=error_factory,
        )
        _validated_mountinfo(
            pinned_root,
            mountinfo_reader=mountinfo_reader,
            storage_name=storage_name,
            error_factory=error_factory,
        )
        counts = _prepare_directory(
            root_fd,
            is_root=True,
            root_device=opened.st_dev,
            target_uid=target_uid,
            target_gid=target_gid,
            storage_name=storage_name,
            error_factory=error_factory,
            operations=operations,
        )
        try:
            final_root = operations.lstat(absolute)
        except OSError as exc:
            raise error_factory(
                f"{storage_name} root changed during ownership handoff"
            ) from exc
        _validate_storage_stat(
            final_root,
            root_device=opened.st_dev,
            storage_name=storage_name,
            display_kind="the root",
            error_factory=error_factory,
        )
        if (final_root.st_dev, final_root.st_ino) != identity:
            _fail(
                error_factory,
                f"{storage_name} root changed during ownership handoff",
            )
        pinned_root = _canonical_root_path_from_fd(
            root_fd,
            expected=canonical_root,
            operations=operations,
            storage_name=storage_name,
            error_factory=error_factory,
        )
        _validated_mountinfo(
            pinned_root,
            mountinfo_reader=mountinfo_reader,
            storage_name=storage_name,
            error_factory=error_factory,
        )
    finally:
        operations.close(root_fd)
    return counts


def parse_process_security_status(
    payload: str,
    *,
    error_factory: RuntimeSecurityErrorFactory = RuntimeSecurityError,
) -> dict[str, int]:
    """Parse Linux capability and no-new-privileges fields fail-closed."""

    status: dict[str, int] = {}
    for line in payload.splitlines():
        key, separator, raw_value = line.partition(":")
        if not separator or key not in _SECURITY_STATUS_FIELDS:
            continue
        if key in status:
            _fail(error_factory, f"duplicate process security status field: {key}")
        try:
            status[key] = int(raw_value.strip(), 16 if key.startswith("Cap") else 10)
        except ValueError as exc:
            raise error_factory(
                f"invalid process security status field: {key}"
            ) from exc
    if set(status) != set(_SECURITY_STATUS_FIELDS):
        _fail(error_factory, "could not read complete process security status")
    return status


def read_process_security_status(
    *,
    status_reader: Callable[[], str] | None = None,
    error_factory: RuntimeSecurityErrorFactory = RuntimeSecurityError,
) -> dict[str, int]:
    """Read and parse ``/proc/self/status`` using an injectable reader."""

    if status_reader is None:
        status_reader = _read_process_status
    try:
        payload = status_reader()
    except OSError as exc:
        raise error_factory("could not read complete process security status") from exc
    return parse_process_security_status(payload, error_factory=error_factory)


def effective_capabilities(
    status: Mapping[str, int] | None = None,
    *,
    status_reader: Callable[[], str] | None = None,
    error_factory: RuntimeSecurityErrorFactory = RuntimeSecurityError,
) -> int:
    """Return the effective Linux capability mask."""

    if status is None:
        status = read_process_security_status(
            status_reader=status_reader,
            error_factory=error_factory,
        )
    try:
        return status["CapEff"]
    except KeyError:
        _fail(error_factory, "could not read complete process security status")


def unexpected_supplementary_groups(
    groups: Iterable[int],
    *,
    primary_gid: int,
) -> tuple[int, ...]:
    """Return distinct supplementary groups other than the primary GID."""

    return tuple(sorted({group for group in groups if group != primary_gid}))


def validate_supplementary_groups(
    groups: Iterable[int],
    *,
    primary_gid: int,
    error_factory: RuntimeSecurityErrorFactory = RuntimeSecurityError,
) -> None:
    """Reject supplementary groups that grant authority beyond the primary GID."""

    unexpected = unexpected_supplementary_groups(groups, primary_gid=primary_gid)
    if unexpected:
        _fail(
            error_factory,
            f"runtime retained unexpected supplementary groups: {unexpected!r}",
        )


def set_no_new_privileges(
    *,
    prctl: PrctlCall | None = None,
    errno_reader: Callable[[], int] | None = None,
) -> None:
    """Enable Linux ``PR_SET_NO_NEW_PRIVS`` or raise the kernel ``OSError``."""

    if prctl is None:
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            system_prctl = libc.prctl
        except (AttributeError, OSError) as exc:  # pragma: no cover - platform guard
            raise RuntimeSecurityError("PR_SET_NO_NEW_PRIVS is unavailable") from exc
        system_prctl.argtypes = [ctypes.c_int] * 5
        system_prctl.restype = ctypes.c_int
        prctl = system_prctl
        ctypes.set_errno(0)
    errno_reader = errno_reader or ctypes.get_errno
    if prctl(_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        error_number = errno_reader()
        raise OSError(error_number, os.strerror(error_number))


def validate_runtime_security_status(
    status: Mapping[str, int],
    *,
    error_factory: RuntimeSecurityErrorFactory = RuntimeSecurityError,
) -> None:
    """Require empty capability sets and enabled no-new-privileges."""

    if any(key not in status for key in _SECURITY_STATUS_FIELDS):
        _fail(error_factory, "could not read complete process security status")
    if any(status[key] for key in _CAPABILITY_FIELDS):
        _fail(
            error_factory,
            "runtime retained Linux capabilities after dropping privileges",
        )
    if status["NoNewPrivs"] != 1:
        _fail(error_factory, "runtime did not enable no-new-privileges")


def system_runtime_identity_operations() -> RuntimeIdentityOperations:
    """Return the current platform's process identity and security calls."""

    try:
        return RuntimeIdentityOperations(
            geteuid=os.geteuid,
            getegid=os.getegid,
            getgroups=os.getgroups,
            setgroups=os.setgroups,
            setgid=os.setgid,
            setuid=os.setuid,
            set_no_new_privileges=set_no_new_privileges,
            read_security_status=read_process_security_status,
        )
    except AttributeError as exc:  # pragma: no cover - non-POSIX portability guard
        raise RuntimeSecurityError(
            "process identity operations are unavailable"
        ) from exc


def drop_runtime_identity(
    target_uid: int,
    target_gid: int,
    *,
    operations: RuntimeIdentityOperations | None = None,
    error_factory: RuntimeSecurityErrorFactory = RuntimeSecurityError,
) -> dict[str, int]:
    """Drop root identity and verify the resulting Linux security boundary.

    Root clears supplementary groups before changing GID and UID.  Already
    unprivileged processes must already have the requested effective identity.
    In both cases no-new-privileges is enabled and the post-transition
    capability, group, and identity state is verified before returning.
    """

    if target_uid < 0 or target_gid < 0:
        raise ValueError("target UID and GID must be non-negative")
    operations = operations or system_runtime_identity_operations()
    if operations.geteuid() == 0:
        operations.setgroups([])
        operations.setgid(target_gid)
        operations.setuid(target_uid)

    effective_uid = operations.geteuid()
    effective_gid = operations.getegid()
    if (effective_uid, effective_gid) != (target_uid, target_gid):
        _fail(
            error_factory,
            f"runtime identity must be {target_uid}:{target_gid}, "
            f"found {effective_uid}:{effective_gid}",
        )

    operations.set_no_new_privileges()
    validate_supplementary_groups(
        operations.getgroups(),
        primary_gid=effective_gid,
        error_factory=error_factory,
    )
    status = dict(operations.read_security_status())
    validate_runtime_security_status(status, error_factory=error_factory)
    return status
