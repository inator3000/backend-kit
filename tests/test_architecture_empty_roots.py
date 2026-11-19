"""An architecture rule with nothing to read refuses instead of passing.

After a rename (``app/application`` → ``app/core``) or a typo, a rule that
finds no file finds no violation either, and the consumer's test goes on
passing while it checks nothing.
"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from inator_backend_kit.architecture_testing import (
    ImportBoundaryPolicy,
    ImportCyclePolicy,
    RouteAdapterPolicy,
    find_import_boundary_violations,
    find_import_cycle_violations,
    find_port_type_violations,
    find_route_adapter_violations,
    find_transaction_boundaries,
    find_transaction_boundary_violations,
)

_counter = itertools.count()

RULES = {
    "import boundary": lambda root: find_import_boundary_violations(
        root,
        policy=ImportBoundaryPolicy(
            package="app.application",
            forbidden_prefixes=("fastapi",),
            allowed_application_prefixes=("app.application",),
        ),
    ),
    "route adapter": lambda root: find_route_adapter_violations(
        root,
        policy=RouteAdapterPolicy(
            package="app.transport.http", delegate_prefixes=("app.application",)
        ),
    ),
    "transaction boundary": lambda root: find_transaction_boundary_violations(
        root, allowed_relative_globs=("uow.py",)
    ),
    "transaction inventory": lambda root: find_transaction_boundaries(root),
    "import cycle": lambda root: find_import_cycle_violations(
        root, policy=ImportCyclePolicy(package="app")
    ),
}


@pytest.mark.parametrize("rule", sorted(RULES))
def test_a_missing_root_is_refused(rule: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="root"):
        RULES[rule](tmp_path / "aplication")


@pytest.mark.parametrize("rule", sorted(RULES))
def test_a_root_without_python_files_is_refused(rule: str, tmp_path: Path) -> None:
    (tmp_path / "application").mkdir()
    (tmp_path / "application" / "README.md").write_text("moved to app/core\n")
    with pytest.raises(ValueError, match="no Python file"):
        RULES[rule](tmp_path / "application")


@pytest.mark.parametrize("rule", sorted(RULES))
def test_a_directory_with_sources_is_still_checked(rule: str, tmp_path: Path) -> None:
    root = tmp_path / "application"
    root.mkdir()
    (root / "notes.py").write_text("import fastapi\n\nasync def f(db):\n    await db.commit()\n")
    RULES[rule](root)  # does not raise


def test_a_ports_package_without_a_protocol_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = f"emptyportsapp{next(_counter)}"
    (tmp_path / app / "ports").mkdir(parents=True)
    (tmp_path / app / "__init__.py").write_text("")
    (tmp_path / app / "ports" / "__init__.py").write_text("")
    (tmp_path / app / "ports" / "notes.py").write_text(
        "class NoteRepository:\n    def find(self) -> dict: ...\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ValueError, match="defines no Protocol"):
        find_port_type_violations(f"{app}.ports")
