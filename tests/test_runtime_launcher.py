"""The file-store launcher: which commands get the store, what root does
before it drops to the app identity, what the command inherits."""

from __future__ import annotations

import os

import pytest

from inator_backend_kit import runtime_launcher
from inator_backend_kit.runtime_launcher import command_needs_storage, launch

PY = "/app/backend/.venv/bin/python"


@pytest.mark.parametrize(
    ("argv", "needs"),
    [
        ([PY, "-m", "scripts.entrypoint", "--host", "0.0.0.0"], True),
        ([PY, "-m", "scripts.entrypoint", "--migrate-only"], False),
        ([PY, "-m", "scripts.entrypoint", "--migration-preflight"], False),
        ([PY, "-m", "inator_backend_kit.storage_probe", "--root", "/s"], True),
        ([PY, "-m", "scripts.storage_probe"], True),
        ([PY, "-m", "scripts.export_openapi"], False),
        ([PY, "scripts/entrypoint.py"], False),
        ([PY], False),
    ],
)
def test_only_the_api_and_the_storage_probe_need_the_store(argv, needs) -> None:
    assert command_needs_storage(argv) is needs


class Exec(Exception):
    pass


@pytest.fixture
def system(monkeypatch, tmp_path):
    """The privileged calls, recorded; ``exec`` stops the launcher."""

    seen: dict = {"handoff": None, "dropped": None, "exec": None}

    def handoff(root, **options):
        seen["handoff"] = (root, options)
        return 2, 3

    def drop(uid, gid, **_options):
        seen["dropped"] = (uid, gid)

    def execvpe(program, argv, env):
        seen["exec"] = (program, argv, dict(env))
        raise Exec

    monkeypatch.setattr(runtime_launcher, "prepare_fd_pinned_ownership", handoff)
    monkeypatch.setattr(runtime_launcher, "drop_runtime_identity", drop)
    monkeypatch.setattr(os, "execvpe", execvpe)
    monkeypatch.delenv("TMPDIR", raising=False)
    seen["root"] = tmp_path / "family-files"
    seen["root"].mkdir()
    return seen


def test_root_hands_the_store_over_spools_on_it_and_drops(system, monkeypatch, capsys) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    command = [PY, "-m", "scripts.entrypoint", "--port", "8000"]
    with pytest.raises(Exec):
        launch(command, storage_root=system["root"], storage_name="family-files")
    root, options = system["handoff"]
    assert root == system["root"]
    assert (options["target_uid"], options["target_gid"], options["storage_name"]) == (
        10001,
        10001,
        "family-files",
    )
    assert options["error_factory"] is runtime_launcher.UnsafeRuntimeStorage
    assert system["dropped"] == (10001, 10001)
    program, argv, env = system["exec"]
    assert (program, argv) == (PY, command)
    spool = system["root"] / ".multipart-spool"
    assert env["TMPDIR"] == str(spool) and spool.is_dir()
    assert spool.stat().st_mode & 0o777 == 0o700
    assert env["HOME"] == "/nonexistent"
    assert "Prepared family-files ownership for 2 directories and 3 files" in capsys.readouterr().out


def test_a_migration_never_touches_the_store(system, monkeypatch) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(Exec):
        launch(
            [PY, "-m", "scripts.entrypoint", "--migrate-only"],
            storage_root=system["root"],
            storage_name="family-files",
            uid=20002,
            gid=20003,
        )
    assert system["handoff"] is None
    assert system["dropped"] == (20002, 20003)
    assert "TMPDIR" not in system["exec"][2]
    assert not (system["root"] / ".multipart-spool").exists()


def test_without_root_nothing_is_handed_over(system, monkeypatch) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 10001)
    with pytest.raises(Exec):
        launch([PY, "-m", "scripts.entrypoint"], storage_root=system["root"], storage_name="x")
    assert system["handoff"] is None
    assert system["dropped"] == (10001, 10001)
    assert system["exec"][2]["TMPDIR"] == str(system["root"] / ".multipart-spool")


def test_an_empty_command_is_refused(system) -> None:
    with pytest.raises(SystemExit, match="requires a command"):
        launch([], storage_root=system["root"], storage_name="x")
    assert system["dropped"] is None
