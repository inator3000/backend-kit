"""Does the suite notice when a query loses its workspace filter?

The sweep removes each ``<something>.workspace_id == <value>`` condition in
the application's source, one at a time, by rewriting it to a condition that
is always true (the column compared with itself, which holds in a query and
in plain Python alike), runs the tests, and puts the file back. A mutant the tests
kill is a filter the suite protects. A mutant that survives is either a query
no test would catch leaking, or an equivalent mutant (a second filter on a
join, a primary-key lookup after an ownership check); the second kind goes
into an allow-list file with its reason, and the sweep fails on the rest.

It runs the suite once per filter, so it is an audit tool, not a CI step::

    python -m inator_backend_kit.workspace_filter_sweep app \\
        --allow tests/workspace-filter-sweep.toml -- tests/test_workspace_isolation.py

Run it from the directory the tests run from, on a clean checkout: it edits
the source files in place and restores them, also when it is interrupted
(Ctrl-C) or the command is terminated (SIGTERM, SIGHUP). Nothing can restore
after SIGKILL or a power cut: ``git diff`` shows what was left.

An ownership check written ``<something>.workspace_id != <value>`` (the
guard after a lookup by primary key) is removed the same way: rewritten to a
condition that is never true, so the guard never refuses.

Only ``==`` and ``!=`` comparisons are mutated. A filter written another way
is reported as not swept: ``filter_by(workspace_id=...)``, ``.in_(...)``,
``in`` and ``not in``, a column named by a string (``table.c["workspace_id"]``,
``getattr(row, "workspace_id")``) in a comparison, a ``.get(...)`` keyed by a
mapping that names it, and a comparison inside a string that holds a SQL
keyword or is handed to ``text()``. A SQL fragment in a plain string without
a keyword (``" AND workspace_id = :w"``) is not recognised.
``--fail-on-not-swept`` makes those a failure too.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import signal
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "FilterMutant",
    "SweepReport",
    "find_workspace_filters",
    "load_allowed_survivors",
    "main",
    "sweep_workspace_filters",
]

_SKIPPED_DIRECTORIES = frozenset({"__pycache__", ".venv", "node_modules", ".git"})


@dataclass(frozen=True, slots=True)
class FilterMutant:
    """One workspace filter and where it stands.

    ``key`` names it without a line number, so an allow-list entry survives
    edits elsewhere in the file: the file, the enclosing function and the
    filter's text, with ``#2`` on the second equal filter of a function.
    """

    file: Path
    line: int
    scope: str
    text: str
    key: str
    start: int
    end: int
    replacement: str


@dataclass(frozen=True, slots=True)
class SweepReport:
    """What the sweep found, as lists of :attr:`FilterMutant.key`."""

    killed: tuple[str, ...]
    survived: tuple[str, ...]
    allowed: tuple[str, ...]
    stale_allowed: tuple[str, ...]
    not_swept: tuple[str, ...]

    @property
    def ok(self) -> bool:
        """No unexplained survivor and no allow-list entry without a mutant."""

        return not self.survived and not self.stale_allowed

    @property
    def complete(self) -> bool:
        """``ok``, and every workspace filter was one the sweep could remove."""

        return self.ok and not self.not_swept


def _python_files(paths: Iterable[Path]) -> list[Path]:
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            files.extend(
                candidate
                for candidate in sorted(path.rglob("*.py"))
                if not _SKIPPED_DIRECTORIES.intersection(candidate.parts)
            )
        elif path.suffix == ".py":
            files.append(path)
        else:
            raise ValueError(f"{path} is neither a directory nor a Python file")
    return files


def _is_workspace_column(node: ast.expr, field: str) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == field


def _names_workspace_column(node: ast.expr, field: str) -> bool:
    """The column spelled as a string: ``table.c["workspace_id"]`` or
    ``getattr(row, "workspace_id")``."""

    if isinstance(node, ast.Subscript):
        return isinstance(node.slice, ast.Constant) and node.slice.value == field
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value == field
    )


class _FilterFinder(ast.NodeVisitor):
    def __init__(self, field: str) -> None:
        self.field = field
        self.scope: list[str] = []
        self.found: list[tuple[ast.Compare, ast.expr, str]] = []
        self.other_mentions: list[tuple[int, str]] = []
        self._docstrings: set[int] = set()
        self._text_arguments: set[int] = set()
        self._sql_filter = re.compile(
            rf"\b{re.escape(field)}\b\s*(=(?!=)|!=|<>|\bin\b|\bis\b)", re.IGNORECASE
        )
        # ``workspace_id=%s`` is also how a log line reads; SQL has a verb.
        self._sql_word = re.compile(r"\b(select|update|delete|where|join)\b", re.IGNORECASE)

    def _note_docstring(self, node: ast.AST) -> None:
        body = getattr(node, "body", [])
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            self._docstrings.add(id(body[0].value))

    def visit_Module(self, node: ast.Module) -> None:
        self._note_docstring(node)
        self.generic_visit(node)

    def _visit_scope(self, node: ast.AST) -> None:
        self._note_docstring(node)
        self.scope.append(node.name)  # type: ignore[attr-defined]
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = _visit_scope
    visit_AsyncFunctionDef = _visit_scope
    visit_ClassDef = _visit_scope

    def visit_Compare(self, node: ast.Compare) -> None:
        sides = [node.left, *node.comparators]
        if len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.NotEq)):
            left, right = sides
            # ``Model.workspace_id == value``, the same written in reverse,
            # or the ``!=`` of an ownership check after a lookup.
            column = next(
                (side for side in (left, right) if _is_workspace_column(side, self.field)),
                None,
            )
            if column is not None:
                self.found.append((node, column, ".".join(self.scope) or "<module>"))
        elif any(_is_workspace_column(side, self.field) for side in sides):
            # ``row.workspace_id not in member_workspaces``, a chain: no
            # always-true rewrite is known for them.
            self.other_mentions.append((node.lineno, f"{self.field} in a comparison"))
        if any(_names_workspace_column(side, self.field) for side in sides):
            self.other_mentions.append((node.lineno, f"{self.field} named by a string"))
        self.generic_visit(node)

    def _note_sql(self, node: ast.expr, value: str) -> None:
        # A filter inside a SQL string cannot be removed here; say so. SQL
        # is a string with a SQL keyword, or one handed to ``text()``.
        if self._sql_filter.search(value) and (
            id(node) in self._text_arguments or self._sql_word.search(value)
        ):
            self.other_mentions.append((node.lineno, f"{self.field} in a SQL string"))

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and id(node) not in self._docstrings:
            self._note_sql(node, node.value)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        # One string: its keyword and its comparison may stand in different
        # parts, around a placeholder.
        self._note_sql(
            node,
            "{}".join(
                part.value
                for part in node.values
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            ),
        )
        for part in node.values:
            if not isinstance(part, ast.Constant):
                self.visit(part)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        # ``Model.workspace_id.in_(...)`` and the like: a filter this sweep
        # does not know how to remove.
        if (
            isinstance(node.value, ast.Attribute)
            and node.value.attr == self.field
            and node.attr in {"in_", "is_", "__eq__"}
        ):
            self.other_mentions.append((node.lineno, f".{self.field}.{node.attr}(...)"))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if any(keyword.arg == self.field for keyword in node.keywords) and (
            isinstance(node.func, ast.Attribute) and node.func.attr == "filter_by"
        ):
            self.other_mentions.append((node.lineno, f"filter_by({self.field}=...)"))
        # ``session.get(Model, {"id": ..., "workspace_id": ...})``: a
        # composite key that carries the workspace.
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and any(
                isinstance(argument, ast.Dict)
                and any(
                    isinstance(key, ast.Constant) and key.value == self.field
                    for key in argument.keys
                )
                for argument in node.args
            )
        ):
            self.other_mentions.append((node.lineno, f"get(..., {{{self.field!r}: ...}})"))
        called = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
        if called == "text":
            self._text_arguments.update(id(argument) for argument in node.args)
        self.generic_visit(node)


def _offsets(source: str) -> list[int]:
    """The byte offset each line starts at, for AST columns (UTF-8 bytes)."""

    offsets = [0]
    for line in source.encode().splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    return offsets


def _find_in_file(
    file: Path,
    field: str,
) -> tuple[list[FilterMutant], list[str]]:
    encoded = file.read_bytes()
    source = encoded.decode("utf-8")
    finder = _FilterFinder(field)
    finder.visit(ast.parse(source, filename=str(file)))
    offsets = _offsets(source)

    def span(node: ast.expr) -> tuple[int, int]:
        return (
            offsets[node.lineno - 1] + node.col_offset,
            offsets[node.end_lineno - 1] + node.end_col_offset,  # type: ignore[operator]
        )

    mutants: list[FilterMutant] = []
    seen: dict[tuple[str, str], int] = {}
    for compare, column, scope in sorted(finder.found, key=lambda item: span(item[0])):
        start, end = span(compare)
        text = " ".join(encoded[start:end].decode().split())
        column_start, column_end = span(column)
        occurrence = seen[(scope, text)] = seen.get((scope, text), 0) + 1
        key = f"{file.as_posix()}::{scope}::{text}"
        if occurrence > 1:
            key += f"#{occurrence}"
        mutants.append(
            FilterMutant(
                file=file,
                line=compare.lineno,
                scope=scope,
                text=text,
                key=key,
                start=start,
                end=end,
                # The column compared with itself: always true as SQL (a
                # workspace column is NOT NULL) and as plain Python, where
                # the comparison may run on loaded values. For ``!=`` it is
                # always false: the ownership check never fires.
                replacement="({0} {1} {0})".format(
                    encoded[column_start:column_end].decode(),
                    "==" if isinstance(compare.ops[0], ast.Eq) else "!=",
                ),
            )
        )
    not_swept = [f"{file.as_posix()}:{line} {what}" for line, what in finder.other_mentions]
    return mutants, not_swept


def find_workspace_filters(
    paths: Iterable[Path],
    *,
    field: str = "workspace_id",
) -> tuple[list[FilterMutant], list[str]]:
    """Every ``==`` or ``!=`` workspace filter under ``paths``, and what is not swept."""

    mutants: list[FilterMutant] = []
    not_swept: list[str] = []
    for file in _python_files(paths):
        found, other = _find_in_file(file, field)
        mutants.extend(found)
        not_swept.extend(other)
    return mutants, not_swept


def load_allowed_survivors(path: Path) -> dict[str, str]:
    """Read the allow-list: mutant key to the reason it is equivalent.

    The file is TOML, one table per equivalent mutant::

        [[equivalent]]
        mutant = "app/infrastructure/mail.py::load_account::Account.workspace_id == workspace_id"
        reason = "primary-key lookup after the ownership check above"
    """

    document = tomllib.loads(path.read_text(encoding="utf-8"))
    unknown = set(document) - {"equivalent"}
    if unknown:
        raise ValueError(f"{path}: unknown keys {sorted(unknown)}")
    allowed: dict[str, str] = {}
    for entry in document.get("equivalent", []):
        mutant, reason = entry.get("mutant"), entry.get("reason")
        if not isinstance(mutant, str) or not mutant:
            raise ValueError(f"{path}: an [[equivalent]] entry has no mutant")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"{path}: {mutant} has no reason")
        if set(entry) - {"mutant", "reason"}:
            raise ValueError(f"{path}: {mutant} has unknown keys")
        if mutant in allowed:
            raise ValueError(f"{path}: {mutant} is listed twice")
        allowed[mutant] = reason
    return allowed


def _drop_bytecode(file: Path) -> None:
    # A rewrite within the same second and of the same size would otherwise
    # be served from the stale .pyc.
    for cached in (file.parent / "__pycache__").glob(f"{file.stem}.*.pyc"):
        cached.unlink(missing_ok=True)


def _suite_passes(command: Sequence[str], timeout: float) -> bool:
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        completed = subprocess.run(
            list(command),
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        # A filter whose loss hangs the suite is noticed, too.
        return False
    return completed.returncode == 0


def sweep_workspace_filters(
    paths: Iterable[Path],
    test_command: Sequence[str],
    *,
    allowed: dict[str, str] | None = None,
    field: str = "workspace_id",
    timeout: float = 600.0,
    progress: Callable[[str], None] | None = None,
) -> SweepReport:
    """Remove each workspace filter in turn and run ``test_command``.

    Raises ``RuntimeError`` when there is no filter to remove (a wrong
    path or column name must not look like a clean result), and when the
    command fails before any filter is removed: a red suite kills every
    mutant and proves nothing.

    Each file is restored when an exception unwinds the call, Ctrl-C
    included. The command line also turns SIGTERM and SIGHUP into such an
    exception; a program that calls this function and may be terminated has
    to do the same.
    """

    say = progress or (lambda _line: None)
    allowed = dict(allowed or {})
    mutants, not_swept = find_workspace_filters(paths, field=field)
    if not mutants:
        # Zero survivors of zero filters would read as a clean result.
        raise RuntimeError(
            f"no {field} comparison to sweep under the given paths"
            + (f" ({len(not_swept)} written another way)" if not_swept else "")
        )
    if not _suite_passes(test_command, timeout):
        raise RuntimeError("the test command fails before any filter is removed")

    killed: list[str] = []
    survived: list[str] = []
    excused: list[str] = []
    for mutant in mutants:
        original = mutant.file.read_bytes()
        try:
            mutant.file.write_bytes(
                original[: mutant.start]
                + mutant.replacement.encode()
                + original[mutant.end :]
            )
            _drop_bytecode(mutant.file)
            passed = _suite_passes(test_command, timeout)
        finally:
            mutant.file.write_bytes(original)
            _drop_bytecode(mutant.file)
        if not passed:
            killed.append(mutant.key)
            say(f"KILLED   {mutant.file.as_posix()}:{mutant.line} {mutant.text}")
        elif mutant.key in allowed:
            excused.append(mutant.key)
            say(f"ALLOWED  {mutant.file.as_posix()}:{mutant.line} {mutant.text}")
        else:
            survived.append(mutant.key)
            say(f"SURVIVED {mutant.file.as_posix()}:{mutant.line} {mutant.text}")

    # An entry is stale when its filter is gone, or when the tests now kill
    # it: either way the file claims an exception that no longer exists.
    stale = sorted(set(allowed) - set(excused))
    return SweepReport(
        killed=tuple(killed),
        survived=tuple(survived),
        allowed=tuple(excused),
        stale_allowed=tuple(stale),
        not_swept=tuple(not_swept),
    )


@contextmanager
def _stopping_restores_the_file() -> Iterator[None]:
    """Turn SIGTERM and SIGHUP into an exit that unwinds the sweep.

    By default they end the process at once, between the write of a mutant
    and its restore. A closed terminal, a dropped SSH session, ``timeout``
    and a cancelled job send them. A signal the process was started to
    ignore (``nohup``) stays ignored: the run was meant to outlive it.
    """

    def stop(signum: int, _frame: object) -> None:
        # The first signal unwinds the sweep. One that follows milliseconds
        # later (``timeout``, a closing terminal) must not interrupt the
        # write that puts the file back.
        for other in signals:
            signal.signal(other, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    signals = [
        signum
        for name in ("SIGTERM", "SIGHUP")
        if (signum := getattr(signal, name, None)) is not None
        and signal.getsignal(signum) is not signal.SIG_IGN
    ]
    previous = {signum: signal.signal(signum, stop) for signum in signals}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m inator_backend_kit.workspace_filter_sweep",
        description=(
            "Remove each workspace filter in turn and run the tests. Exit 0 "
            "when every surviving mutant is in the allow-list, 1 when one is "
            "not or an allow-list entry is stale (or, with --fail-on-not-swept, "
            "a filter could not be removed), 2 when the run could not "
            "start or proved nothing: a path, source file or allow-list that "
            "cannot be read, no filter to remove, or tests that fail before "
            "any is removed."
        ),
    )
    parser.add_argument("paths", nargs="+", type=Path, help="source files or directories")
    parser.add_argument("--allow", type=Path, help="TOML allow-list of equivalent mutants")
    parser.add_argument("--field", default="workspace_id", help="the workspace column")
    parser.add_argument("--timeout", type=float, default=600.0, help="seconds per suite run")
    parser.add_argument(
        "--list", action="store_true", help="print the filters and their keys, run nothing"
    )
    parser.add_argument(
        "--fail-on-not-swept",
        action="store_true",
        help="exit 1 also when a workspace filter is written in a form the sweep cannot remove",
    )
    parser.epilog = "After --: the pytest arguments (default: tests)."
    arguments = list(sys.argv[1:] if argv is None else argv)
    tests = ["tests"]
    if "--" in arguments:
        split = arguments.index("--")
        arguments, tests = arguments[:split], arguments[split + 1 :] or tests
    options = parser.parse_args(arguments)
    try:
        return _run(options, tests)
    except (RuntimeError, ValueError, OSError, SyntaxError) as error:
        # A run that could not start or proved nothing; never status 1,
        # which says the tests ran and a filter is unprotected.
        print(f"error: {error}", file=sys.stderr)
        return 2


def _run(options: argparse.Namespace, tests: Sequence[str]) -> int:
    command = [sys.executable, "-B", "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *tests]

    if options.list:
        mutants, not_swept = find_workspace_filters(options.paths, field=options.field)
        for mutant in mutants:
            print(mutant.key)
        for line in not_swept:
            print(f"not swept: {line}")
        return 0

    allowed = load_allowed_survivors(options.allow) if options.allow else {}
    with _stopping_restores_the_file():
        report = sweep_workspace_filters(
            options.paths,
            command,
            allowed=allowed,
            field=options.field,
            timeout=options.timeout,
            progress=lambda line: print(line, flush=True),
        )

    total = len(report.killed) + len(report.survived) + len(report.allowed)
    print(
        f"{len(report.killed)} of {total} killed, {len(report.allowed)} allowed, "
        f"{len(report.survived)} survived"
    )
    for key in report.survived:
        print(f"unexplained survivor: {key}")
    for key in report.stale_allowed:
        print(f"allow-list entry without a surviving mutant: {key}")
    for line in report.not_swept:
        print(f"not swept: {line}")
    passed = report.complete if options.fail_on_not_swept else report.ok
    return 0 if passed else 1


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
