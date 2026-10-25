"""The release-gate storage probe refuses what the first deploy must not
have: the wrong identity, capabilities, uploads spooled off the store."""

from __future__ import annotations

import os

import pytest

from inator_backend_kit import storage_probe


@pytest.fixture
def as_app(monkeypatch, tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    (root / ".multipart-spool").mkdir()
    monkeypatch.setattr(os, "geteuid", lambda: 10001)
    monkeypatch.setattr(os, "getegid", lambda: 10001)
    monkeypatch.setattr(storage_probe, "_capabilities", lambda: {"CapEff": 0, "CapPrm": 0, "CapAmb": 0})
    monkeypatch.setenv("TMPDIR", str(root / ".multipart-spool"))
    monkeypatch.setenv("DISK_RESERVE_BYTES", "0")
    return root


def test_the_probe_passes_on_a_usable_store_and_leaves_no_file(as_app, capsys) -> None:
    storage_probe.probe(as_app)
    assert "Storage probe passed" in capsys.readouterr().out
    leftovers = [path for path in as_app.rglob("*") if path.is_file()]
    assert leftovers == []


def test_the_wrong_identity_fails(as_app, monkeypatch) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(SystemExit, match="not 10001:10001"):
        storage_probe.probe(as_app)
    storage_probe.probe(as_app, uid=0, gid=10001)


def test_held_capabilities_fail(as_app, monkeypatch) -> None:
    monkeypatch.setattr(storage_probe, "_capabilities", lambda: {"CapEff": 1 << 0, "CapPrm": 0, "CapAmb": 0})
    with pytest.raises(SystemExit, match="capabilities"):
        storage_probe.probe(as_app)


def test_uploads_spooled_off_the_store_fail(as_app, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    with pytest.raises(SystemExit, match="spool"):
        storage_probe.probe(as_app)


def test_the_command_line_needs_a_root(capsys) -> None:
    with pytest.raises(SystemExit):
        storage_probe.main(["--hold-ready-file", "/tmp/x"])
    assert "--root" in capsys.readouterr().err
