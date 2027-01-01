from __future__ import annotations

from dataclasses import replace
import errno
import os
from pathlib import Path
from typing import Any

import pytest

from inator_backend_kit.runtime_security import (
    RuntimeIdentityOperations,
    RuntimeSecurityError,
    drop_runtime_identity,
    effective_capabilities,
    mountinfo_has_nested_mount,
    parse_process_security_status,
    prepare_fd_pinned_ownership,
    read_process_security_status,
    set_no_new_privileges,
    system_runtime_filesystem_operations,
    unexpected_supplementary_groups,
    validate_runtime_security_status,
    validate_supplementary_groups,
)


_MOUNTINFO_WITHOUT_TEST_MOUNTS = "1 0 0:1 / / rw - ext4 /dev/root rw"
_SAFE_STATUS = {
    "CapEff": 0,
    "CapPrm": 0,
    "CapInh": 0,
    "CapAmb": 0,
    "NoNewPrivs": 1,
}


class ConsumerStorageError(RuntimeError):
    pass


def _mountinfo_reader() -> str:
    return _MOUNTINFO_WITHOUT_TEST_MOUNTS


def _stat_with_device(item: os.stat_result, device: int) -> os.stat_result:
    values = list(item)
    values[2] = device
    return os.stat_result(values)


def test_nested_mount_detection_is_path_bounded_and_decodes_kernel_escapes() -> None:
    payload = "\n".join(
        (
            "1 0 0:1 / / rw - ext4 /dev/root rw",
            "2 1 0:2 / /app/runtime\\040files rw - ext4 /dev/data rw",
        )
    )

    assert not mountinfo_has_nested_mount(Path("/app/runtime files"), payload)
    assert not mountinfo_has_nested_mount(Path("/app/runtime"), payload)
    assert mountinfo_has_nested_mount(
        Path("/app/runtime files"),
        payload + "\n3 2 0:3 / /app/runtime\\040files/nested rw - tmpfs tmpfs rw",
    )
    assert not mountinfo_has_nested_mount(Path("/"), _MOUNTINFO_WITHOUT_TEST_MOUNTS)
    assert mountinfo_has_nested_mount(
        Path("/"),
        _MOUNTINFO_WITHOUT_TEST_MOUNTS + "\n4 1 0:4 / /proc rw - proc proc rw",
    )


def test_malformed_mountinfo_fails_closed_with_consumer_error_type() -> None:
    for payload in ("", "malformed", "- 0 0:1 / / rw ext4 /dev/root rw"):
        with pytest.raises(
            ConsumerStorageError, match="could not validate replay-files"
        ):
            mountinfo_has_nested_mount(
                Path("/app/replay-files"),
                payload,
                storage_name="replay-files",
                error_factory=ConsumerStorageError,
            )


def test_fd_pinned_handoff_is_idempotent_and_preserves_regular_tree(
    tmp_path: Path,
) -> None:
    nested = tmp_path / "workspace" / "month"
    nested.mkdir(parents=True)
    document = nested / "document.pdf"
    document.write_bytes(b"private-payload")

    expected = (os.getuid(), os.getgid())
    for _ in range(2):
        assert prepare_fd_pinned_ownership(
            tmp_path,
            target_uid=expected[0],
            target_gid=expected[1],
            storage_name="health-files",
            mountinfo_reader=_mountinfo_reader,
        ) == (3, 1)
    assert document.read_bytes() == b"private-payload"


@pytest.mark.parametrize("unsafe_kind", ("symlink", "fifo", "hardlink"))
def test_fd_pinned_handoff_rejects_escaping_or_special_objects(
    tmp_path: Path,
    unsafe_kind: str,
) -> None:
    if unsafe_kind == "symlink":
        (tmp_path / "unsafe").symlink_to(tmp_path.parent)
    elif unsafe_kind == "fifo":
        os.mkfifo(tmp_path / "unsafe")
    else:
        source = tmp_path / "source"
        source.write_bytes(b"shared-inode")
        os.link(source, tmp_path / "unsafe")

    with pytest.raises(RuntimeSecurityError):
        prepare_fd_pinned_ownership(
            tmp_path,
            target_uid=os.getuid(),
            target_gid=os.getgid(),
            mountinfo_reader=_mountinfo_reader,
        )


def test_fd_pinned_handoff_rejects_parent_symlink_hiding_nested_bind_mount(
    tmp_path: Path,
) -> None:
    real_parent = tmp_path / "real-parent"
    storage = real_parent / "storage"
    nested = storage / "nested"
    nested.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(real_parent, target_is_directory=True)
    aliased_storage = alias / "storage"
    mountinfo = _MOUNTINFO_WITHOUT_TEST_MOUNTS + (
        f"\n2 1 0:1 / {nested} rw - ext4 /dev/root rw"
    )

    assert not mountinfo_has_nested_mount(aliased_storage, mountinfo)
    assert mountinfo_has_nested_mount(storage, mountinfo)
    with pytest.raises(RuntimeSecurityError, match="symlinked component"):
        prepare_fd_pinned_ownership(
            aliased_storage,
            target_uid=os.getuid(),
            target_gid=os.getgid(),
            mountinfo_reader=lambda: mountinfo,
        )


def test_fd_pinned_handoff_rejects_device_crossing_from_injected_operations(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    target.write_bytes(b"payload")
    operations = system_runtime_filesystem_operations()
    root_device = os.lstat(tmp_path).st_dev

    def crossing_stat(*args: Any, **kwargs: Any) -> os.stat_result:
        item = operations.stat(*args, **kwargs)
        if args[0] == "target":
            return _stat_with_device(item, root_device + 1)
        return item

    with pytest.raises(RuntimeSecurityError, match="nested mount at an entry"):
        prepare_fd_pinned_ownership(
            tmp_path,
            target_uid=os.getuid(),
            target_gid=os.getgid(),
            storage_name="health-files",
            mountinfo_reader=_mountinfo_reader,
            operations=replace(operations, stat=crossing_stat),
        )


@pytest.mark.parametrize("changed_on_check", (1, 2))
def test_fd_pinned_handoff_verifies_the_open_root_canonical_path_before_and_after_walk(
    tmp_path: Path,
    changed_on_check: int,
) -> None:
    operations = system_runtime_filesystem_operations()
    fd_checks = 0

    def changed_fd_target(path: str) -> str:
        nonlocal fd_checks
        if path.startswith("/proc/self/fd/"):
            fd_checks += 1
            if fd_checks == changed_on_check:
                return os.fspath(tmp_path.parent / "replacement")
        return operations.realpath(path)

    with pytest.raises(RuntimeSecurityError, match="changed during ownership handoff"):
        prepare_fd_pinned_ownership(
            tmp_path,
            target_uid=os.getuid(),
            target_gid=os.getgid(),
            mountinfo_reader=_mountinfo_reader,
            operations=replace(operations, realpath=changed_fd_target),
        )
    assert fd_checks == changed_on_check


def test_fd_pinned_handoff_rejects_inode_replacement(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_bytes(b"original")
    operations = system_runtime_filesystem_operations()
    replaced = False

    def racing_open(
        path: str | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal replaced
        if path == "target" and dir_fd is not None and not replaced:
            replaced = True
            # Created while the original still exists and renamed over it, so
            # the replacement has another inode. Unlinking first lets a
            # filesystem hand the freed inode number straight back (the
            # check runner's does), and the swap is then undetectable.
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"replacement")
            replacement.replace(target)
        if dir_fd is None:
            return operations.open(path, flags, mode)
        return operations.open(path, flags, mode, dir_fd=dir_fd)

    with pytest.raises(RuntimeSecurityError, match="changed during ownership handoff"):
        prepare_fd_pinned_ownership(
            tmp_path,
            target_uid=os.getuid(),
            target_gid=os.getgid(),
            mountinfo_reader=_mountinfo_reader,
            operations=replace(operations, open=racing_open),
        )
    assert target.read_bytes() == b"replacement"


def test_fd_pinned_handoff_rejects_symlink_replacement_without_touching_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    target.write_bytes(b"original")
    outside = tmp_path.parent / f"outside-{tmp_path.name}"
    outside.write_bytes(b"private")
    operations = system_runtime_filesystem_operations()
    replaced = False

    def racing_open(
        path: str | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal replaced
        if path == "target" and dir_fd is not None and not replaced:
            replaced = True
            target.unlink()
            target.symlink_to(outside)
        if dir_fd is None:
            return operations.open(path, flags, mode)
        return operations.open(path, flags, mode, dir_fd=dir_fd)

    try:
        with pytest.raises(
            RuntimeSecurityError, match="changed during ownership handoff"
        ):
            prepare_fd_pinned_ownership(
                tmp_path,
                target_uid=os.getuid(),
                target_gid=os.getgid(),
                mountinfo_reader=_mountinfo_reader,
                operations=replace(operations, open=racing_open),
            )
        assert outside.read_bytes() == b"private"
    finally:
        outside.unlink(missing_ok=True)


def test_fd_pinned_handoff_rejects_directory_membership_race(tmp_path: Path) -> None:
    (tmp_path / "initial").write_bytes(b"payload")
    operations = system_runtime_filesystem_operations()
    calls = 0

    def racing_listdir(directory_fd: int) -> list[str]:
        nonlocal calls
        calls += 1
        if calls == 2:
            (tmp_path / "late").write_bytes(b"unobserved")
        return operations.listdir(directory_fd)

    with pytest.raises(RuntimeSecurityError, match="changed during ownership handoff"):
        prepare_fd_pinned_ownership(
            tmp_path,
            target_uid=os.getuid(),
            target_gid=os.getgid(),
            mountinfo_reader=_mountinfo_reader,
            operations=replace(operations, listdir=racing_listdir),
        )


def test_fd_pinned_handoff_rechecks_mountinfo_after_traversal(tmp_path: Path) -> None:
    calls = 0

    def racing_mountinfo() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _MOUNTINFO_WITHOUT_TEST_MOUNTS
        return (
            _MOUNTINFO_WITHOUT_TEST_MOUNTS
            + f"\n2 1 0:2 / {tmp_path}/nested rw - tmpfs tmpfs rw"
        )

    with pytest.raises(RuntimeSecurityError, match="contains a nested mount"):
        prepare_fd_pinned_ownership(
            tmp_path,
            target_uid=os.getuid(),
            target_gid=os.getgid(),
            mountinfo_reader=racing_mountinfo,
        )
    assert calls == 2


def test_process_security_status_parses_capability_masks_and_no_new_privileges() -> (
    None
):
    payload = "\n".join(
        (
            "Name:\tpython",
            "CapInh:\t0000000000000000",
            "CapPrm:\t0000000000000000",
            "CapEff:\t0000000000000004",
            "CapAmb:\t0000000000000000",
            "NoNewPrivs:\t1",
        )
    )

    status = parse_process_security_status(payload)
    assert status == {**_SAFE_STATUS, "CapEff": 4}
    assert read_process_security_status(status_reader=lambda: payload) == status
    assert effective_capabilities(status) == 4


@pytest.mark.parametrize(
    ("payload", "message"),
    (
        ("CapEff:\t0", "complete"),
        (
            "\n".join(
                (
                    "CapEff:\t0",
                    "CapEff:\t0",
                    "CapPrm:\t0",
                    "CapInh:\t0",
                    "CapAmb:\t0",
                    "NoNewPrivs:\t1",
                )
            ),
            "duplicate",
        ),
        (
            "\n".join(
                (
                    "CapEff:\tnot-hex",
                    "CapPrm:\t0",
                    "CapInh:\t0",
                    "CapAmb:\t0",
                    "NoNewPrivs:\t1",
                )
            ),
            "invalid",
        ),
    ),
)
def test_process_security_status_rejects_incomplete_duplicate_or_invalid_fields(
    payload: str,
    message: str,
) -> None:
    with pytest.raises(RuntimeSecurityError, match=message):
        parse_process_security_status(payload)


def test_supplementary_group_validation_ignores_only_primary_membership() -> None:
    assert unexpected_supplementary_groups((10001, 0, 0), primary_gid=10001) == (0,)
    with pytest.raises(RuntimeSecurityError, match=r"\(0,\)"):
        validate_supplementary_groups((10001, 0), primary_gid=10001)
    validate_supplementary_groups((10001, 10001), primary_gid=10001)


def test_no_new_privileges_uses_exact_prctl_operation_and_surfaces_errno() -> None:
    calls: list[tuple[int, int, int, int, int]] = []

    def successful_prctl(*arguments: int) -> int:
        calls.append(arguments)
        return 0

    set_no_new_privileges(prctl=successful_prctl)
    assert calls == [(38, 1, 0, 0, 0)]

    with pytest.raises(OSError) as captured:
        set_no_new_privileges(
            prctl=lambda *_arguments: -1,
            errno_reader=lambda: errno.EPERM,
        )
    assert captured.value.errno == errno.EPERM


def test_runtime_identity_drop_orders_root_transition_and_verifies_security() -> None:
    state = {"uid": 0, "gid": 0}
    calls: list[object] = []

    def set_gid(value: int) -> None:
        calls.append(("gid", value))
        state["gid"] = value

    def set_uid(value: int) -> None:
        calls.append(("uid", value))
        state["uid"] = value

    operations = RuntimeIdentityOperations(
        geteuid=lambda: state["uid"],
        getegid=lambda: state["gid"],
        getgroups=lambda: [10001],
        setgroups=lambda groups: calls.append(("groups", groups)),
        setgid=set_gid,
        setuid=set_uid,
        set_no_new_privileges=lambda: calls.append("no-new-privileges"),
        read_security_status=lambda: _SAFE_STATUS,
    )

    assert drop_runtime_identity(10001, 10001, operations=operations) == _SAFE_STATUS
    assert calls == [
        ("groups", []),
        ("gid", 10001),
        ("uid", 10001),
        "no-new-privileges",
    ]


@pytest.mark.parametrize(
    ("groups", "status", "message"),
    (
        ((10001, 0), _SAFE_STATUS, "supplementary groups"),
        ((10001,), {**_SAFE_STATUS, "CapPrm": 1}, "capabilities"),
        ((10001,), {**_SAFE_STATUS, "NoNewPrivs": 0}, "no-new-privileges"),
    ),
)
def test_runtime_identity_drop_fails_closed_on_post_transition_authority(
    groups: tuple[int, ...],
    status: dict[str, int],
    message: str,
) -> None:
    operations = RuntimeIdentityOperations(
        geteuid=lambda: 10001,
        getegid=lambda: 10001,
        getgroups=lambda: list(groups),
        setgroups=lambda _groups: pytest.fail(
            "must not mutate an unprivileged identity"
        ),
        setgid=lambda _gid: pytest.fail("must not mutate an unprivileged identity"),
        setuid=lambda _uid: pytest.fail("must not mutate an unprivileged identity"),
        set_no_new_privileges=lambda: None,
        read_security_status=lambda: status,
    )

    with pytest.raises(RuntimeSecurityError, match=message):
        drop_runtime_identity(10001, 10001, operations=operations)


def test_runtime_status_validator_requires_complete_mapping() -> None:
    with pytest.raises(RuntimeSecurityError, match="complete"):
        validate_runtime_security_status({"CapEff": 0})


def test_a_compose_project_is_not_handed_to_the_app(tmp_path: Path) -> None:
    (tmp_path / ".env").touch()
    (tmp_path / "docker-compose.yml").touch()
    changed: list[int] = []
    with pytest.raises(RuntimeSecurityError, match="Compose"):
        prepare_fd_pinned_ownership(
            tmp_path,
            target_uid=os.getuid() + 1,
            target_gid=os.getgid(),
            mountinfo_reader=_mountinfo_reader,
            operations=replace(
                system_runtime_filesystem_operations(),
                fchown=lambda fd, uid, gid: changed.append(fd),
            ),
        )
    assert not changed
