"""The workspace-filter sweep, run on a small project with a real pytest suite.

The project has two queries with a workspace filter. Its tests seed two
workspaces with the same note title, so the filter of ``list_notes`` is
protected, and never call ``count_notes``, whose filter can vanish unnoticed.
"""

from __future__ import annotations

import os
import py_compile
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from inator_backend_kit.workspace_filter_sweep import (
    find_workspace_filters,
    load_allowed_survivors,
    main,
    sweep_workspace_filters,
)

_STORE = '''
from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, func, select

metadata = MetaData()
notes = Table(
    "notes",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("workspace_id", Integer, nullable=False),
    Column("title", String, nullable=False),
)


class Notes:
    workspace_id = notes.c.workspace_id


def engine():
    created = create_engine("sqlite://")
    metadata.create_all(created)
    return created


def list_notes(connection, workspace_id):
    return [
        row.title
        for row in connection.execute(
            select(notes).where(Notes.workspace_id == workspace_id).order_by(notes.c.id)
        )
    ]


def count_notes(connection, workspace_id):
    return connection.scalar(
        select(func.count()).select_from(notes).where(
            workspace_id == Notes.workspace_id
        )
    )


def titles_of(connection, workspace_ids):
    return connection.execute(
        select(notes.c.title).where(Notes.workspace_id.in_(workspace_ids))
    ).all()
'''

_TESTS = '''
from store import engine, list_notes, notes


def test_a_workspace_lists_its_own_notes_only():
    with engine().begin() as connection:
        connection.execute(
            notes.insert(),
            [
                {"workspace_id": 1, "title": "shared title"},
                {"workspace_id": 2, "title": "shared title"},
            ],
        )
        assert list_notes(connection, 1) == ["shared title"]
'''

_LIST_FILTER = "store.py::list_notes::Notes.workspace_id == workspace_id"
_COUNT_FILTER = "store.py::count_notes::workspace_id == Notes.workspace_id"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "store.py").write_text(textwrap.dedent(_STORE))
    (tmp_path / "test_store.py").write_text(textwrap.dedent(_TESTS))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _pytest(*arguments: str) -> list[str]:
    return [sys.executable, "-B", "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *arguments]


def test_a_protected_filter_is_killed_and_an_unprotected_one_survives(
    project: Path,
) -> None:
    before = (project / "store.py").read_bytes()

    report = sweep_workspace_filters([Path("store.py")], _pytest("test_store.py"))

    assert report.killed == (_LIST_FILTER,)
    assert report.survived == (_COUNT_FILTER,)
    assert not report.ok
    # A filter the sweep cannot remove is named, not silently passed over.
    assert len(report.not_swept) == 1
    assert ".workspace_id.in_(...)" in report.not_swept[0]
    assert (project / "store.py").read_bytes() == before


def test_a_filter_evaluated_in_python_is_removed_not_broken(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The comparison runs on plain values here, not on a column. A mutant
    # that only works as SQL would raise, and any test that reaches the line
    # would "kill" it, whatever it asserts.
    (tmp_path / "guard.py").write_text(
        textwrap.dedent(
            """
            class Row:
                def __init__(self, workspace_id):
                    self.workspace_id = workspace_id


            def visible(rows, workspace_id):
                return [row for row in rows if row.workspace_id == workspace_id]
            """
        )
    )
    (tmp_path / "test_guard.py").write_text(
        textwrap.dedent(
            """
            from guard import Row, visible


            def test_the_owner_sees_the_own_row():
                assert len(visible([Row(1)], 1)) == 1
            """
        )
    )
    monkeypatch.chdir(tmp_path)

    report = sweep_workspace_filters([Path("guard.py")], _pytest("test_guard.py"))

    assert report.killed == ()
    assert report.survived == ("guard.py::visible::row.workspace_id == workspace_id",)


def test_an_ownership_check_after_a_lookup_is_swept_too(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ``!=`` is how the check after a primary-key lookup is written. It is
    # the check an allow-list reason leans on, so it has to be removable.
    (tmp_path / "guard.py").write_text(
        textwrap.dedent(
            """
            class Row:
                def __init__(self, workspace_id):
                    self.workspace_id = workspace_id


            def owned(row, workspace_id):
                if row is None or row.workspace_id != workspace_id:
                    return None
                return row


            def also_owned(row, workspace_id):
                return None if workspace_id != row.workspace_id else row
            """
        )
    )
    (tmp_path / "test_guard.py").write_text(
        textwrap.dedent(
            """
            from guard import Row, also_owned, owned


            def test_a_foreign_row_is_not_handed_out():
                assert owned(Row(2), 1) is None


            def test_the_own_row_is_handed_out():
                assert also_owned(Row(1), 1) is not None
            """
        )
    )
    monkeypatch.chdir(tmp_path)

    report = sweep_workspace_filters([Path("guard.py")], _pytest("test_guard.py"))

    assert report.killed == ("guard.py::owned::row.workspace_id != workspace_id",)
    assert report.survived == ("guard.py::also_owned::workspace_id != row.workspace_id",)
    assert report.not_swept == ()


def test_a_filter_in_a_sql_string_is_reported_as_not_swept(tmp_path: Path) -> None:
    source = tmp_path / "queries.py"
    source.write_text(
        textwrap.dedent(
            '''
            """Reads notes. Says ``workspace_id = :w`` only here, in prose."""
            from sqlalchemy import text


            def titles(connection, workspace):
                """Documents ``notes.workspace_id = 1`` without running it."""
                label = "workspace_id"
                return connection.execute(
                    text("SELECT title FROM notes WHERE workspace_id = :w"), {"w": workspace}
                )


            def neighbours(connection, workspace):
                return connection.execute(
                    text(f"SELECT 1 FROM notes n WHERE n.workspace_id <> {workspace}")
                )


            def several(connection, log):
                # A log line names the column and is no filter.
                log.info("Live viewer flow workspace_id=%s session_id=%s", 1, 2)
                connection.execute(text("delete from notes where WORKSPACE_ID in (1, 2)"))
                connection.execute(text("UPDATE notes SET title = '' WHERE workspace_id IS NULL"))
            '''
        )
    )

    mutants, not_swept = find_workspace_filters([source])

    assert mutants == []
    assert [line.split(" ", 1)[1] for line in not_swept] == [
        "workspace_id in a SQL string"
    ] * 4
    assert [line.split(" ", 1)[0] for line in not_swept] == [
        f"{source.as_posix()}:{line}" for line in (10, 16, 23, 24)
    ]


def test_a_sql_fragment_is_reported_when_text_or_its_other_half_shows_it_is_sql(
    tmp_path: Path,
) -> None:
    source = tmp_path / "queries.py"
    source.write_text(
        textwrap.dedent(
            '''
            import sqlalchemy as sa
            from sqlalchemy import text


            def owned(connection, alias, workspace):
                connection.execute(text("workspace_id = :w"), {"w": workspace})
                connection.execute(sa.text(f"{alias}.workspace_id = :w"), {"w": workspace})
                query = f"SELECT 1 FROM notes {alias} WHERE {alias}.workspace_id = :w"
                note = f"{alias} has workspace_id = {workspace}"
                check = "expected workspace_id == 3 where it matters"
                return query, note, check
            '''
        )
    )

    _mutants, not_swept = find_workspace_filters([source])

    # The fragments handed to text(), and the f-string whose keyword stands
    # in another part than its comparison; neither the remark nor the ``==``.
    assert [line.split(" ", 1)[0] for line in not_swept] == [
        f"{source.as_posix()}:{line}" for line in (7, 8, 9)
    ]


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT workspace_id = :w AS mine",
        "UPDATE notes SET workspace_id = :w",
        "DELETE FROM notes USING moved ON notes.workspace_id = moved.id",
        "notes WHERE workspace_id = :w",
        "JOIN notes n ON n.workspace_id = w.id",
    ],
)
def test_each_sql_keyword_marks_a_string_as_sql(tmp_path: Path, statement: str) -> None:
    source = tmp_path / "queries.py"
    source.write_text(f"QUERY = {statement!r}\n")

    _mutants, not_swept = find_workspace_filters([source])

    assert not_swept == [f"{source.as_posix()}:1 workspace_id in a SQL string"]


def test_an_allowed_survivor_passes_and_needs_its_reason(project: Path) -> None:
    allow = project / "sweep.toml"
    allow.write_text(
        f'[[equivalent]]\nmutant = "{_COUNT_FILTER}"\nreason = "counted per caller above"\n'
    )

    report = sweep_workspace_filters(
        [Path("store.py")],
        _pytest("test_store.py"),
        allowed=load_allowed_survivors(allow),
    )

    assert report.ok
    assert report.allowed == (_COUNT_FILTER,)
    assert report.survived == ()

    allow.write_text(f'[[equivalent]]\nmutant = "{_COUNT_FILTER}"\nreason = " "\n')
    with pytest.raises(ValueError, match="has no reason"):
        load_allowed_survivors(allow)


def test_an_allow_list_entry_the_tests_now_kill_is_stale(project: Path) -> None:
    report = sweep_workspace_filters(
        [Path("store.py")],
        _pytest("test_store.py"),
        allowed={
            _LIST_FILTER: "claimed equivalent, but a test kills it",
            _COUNT_FILTER: "counted per caller above",
            "store.py::gone::Notes.workspace_id == workspace_id": "the query was deleted",
        },
    )

    assert not report.ok
    assert report.stale_allowed == (
        "store.py::gone::Notes.workspace_id == workspace_id",
        _LIST_FILTER,
    )


def test_a_suite_that_is_red_to_begin_with_proves_nothing(
    project: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (project / "test_store.py").write_text("def test_red():\n    assert False\n")

    with pytest.raises(RuntimeError, match="before any filter is removed"):
        sweep_workspace_filters([Path("store.py")], _pytest("test_store.py"))
    # Not 1: that would read as "the tests ran and a filter is unprotected".
    assert main(["store.py", "--", "test_store.py"]) == 2
    assert "before any filter is removed" in capsys.readouterr().err


def test_a_directory_is_swept_without_its_virtual_environment(project: Path) -> None:
    package = project / "app"
    (package / ".venv" / "lib").mkdir(parents=True)
    (package / "queries.py").write_text(
        "def find(Model, w):\n    return Model.workspace_id == w\n"
    )
    (package / ".venv" / "lib" / "vendored.py").write_text(
        "def find(Model, w):\n    return Model.workspace_id == w\n"
    )

    mutants, _not_swept = find_workspace_filters([Path("app")])

    assert [mutant.file.as_posix() for mutant in mutants] == ["app/queries.py"]


@pytest.mark.parametrize(
    ("document", "problem"),
    [
        ('[[equivalnt]]\nmutant = "a"\nreason = "b"\n', "unknown keys"),
        (
            '[[equivalent]]\nmutant = "a"\nreason = "b"\n'
            '[[equivalent]]\nmutant = "a"\nreason = "c"\n',
            "listed twice",
        ),
        ('[[equivalent]]\nmutant = "a"\nreason = "b"\nline = 3\n', "unknown keys"),
        ('[[equivalent]]\nreason = "b"\n', "has no mutant"),
    ],
)
def test_an_allow_list_that_does_not_say_what_it_means_is_refused(
    tmp_path: Path,
    document: str,
    problem: str,
) -> None:
    # A typo would otherwise drop an entry, or keep one nobody reads.
    allow = tmp_path / "sweep.toml"
    allow.write_text(document)

    with pytest.raises(ValueError, match=problem):
        load_allowed_survivors(allow)


def test_the_file_is_restored_when_the_run_is_interrupted(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = (project / "store.py").read_bytes()
    calls = 0

    def interrupted(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal calls
        calls += 1
        if calls == 1:  # the run before any mutation
            return subprocess.CompletedProcess([], 0)
        assert (project / "store.py").read_bytes() != before
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "run", interrupted)

    with pytest.raises(KeyboardInterrupt):
        sweep_workspace_filters([Path("store.py")], _pytest("test_store.py"))

    assert (project / "store.py").read_bytes() == before


def test_a_mutant_that_hangs_the_suite_counts_as_killed(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def hangs_on_a_mutant(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal calls
        calls += 1
        if calls == 1:  # the run before any mutation
            return subprocess.CompletedProcess(command, 0)
        raise subprocess.TimeoutExpired(command, 1.0)

    monkeypatch.setattr(subprocess, "run", hangs_on_a_mutant)

    report = sweep_workspace_filters([Path("store.py")], _pytest("test_store.py"))

    assert report.killed == (_LIST_FILTER, _COUNT_FILTER)
    assert report.survived == ()


def test_bytecode_that_never_checks_its_source_cannot_hide_a_mutant(
    project: Path,
) -> None:
    # An image built with unchecked-hash bytecode imports the cached module
    # whatever the source says; the sweep must still test what it wrote.
    py_compile.compile(
        "store.py",
        invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
    )

    report = sweep_workspace_filters([Path("store.py")], _pytest("test_store.py"))

    assert report.killed == (_LIST_FILTER,)


def test_the_workspace_column_can_have_another_name(tmp_path: Path) -> None:
    source = tmp_path / "queries.py"
    source.write_text("def find(Model, tenant):\n    return Model.tenant_id == tenant\n")

    assert find_workspace_filters([source]) == ([], [])
    (mutant,), _not_swept = find_workspace_filters([source], field="tenant_id")
    assert mutant.replacement == "(Model.tenant_id == Model.tenant_id)"


def _suite_that_waits_on_a_leak(project: Path, seconds: int) -> None:
    """Make the project's test wait once it sees the neighbour's note."""

    (project / "test_store.py").write_text(
        textwrap.dedent(_TESTS)
        .replace("from store import", "import time\n\nfrom store import")
        .replace(
            'assert list_notes(connection, 1) == ["shared title"]',
            f'if list_notes(connection, 1) != ["shared title"]:\n'
            f"            time.sleep({seconds})\n"
            f"            raise AssertionError",
        )
    )


def _signalled_while_a_mutant_is_in_the_file(
    project: Path,
    stop: signal.Signals,
    *,
    ignore: bool = False,
) -> int:
    """Start the command, send ``stop`` during a mutant run, return its status."""

    store = project / "store.py"
    before = store.read_bytes()
    sweep = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "inator_backend_kit.workspace_filter_sweep",
            "store.py",
            "--",
            "test_store.py",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        # Ignored from the start, as ``nohup`` starts a command, or the
        # default: never whatever the test run itself was started with.
        preexec_fn=lambda: signal.signal(
            stop, signal.SIG_IGN if ignore else signal.SIG_DFL
        ),
    )
    try:
        deadline = time.monotonic() + 60
        while store.read_bytes() == before:
            assert sweep.poll() is None, "the sweep ended before it wrote a mutant"
            assert time.monotonic() < deadline
            time.sleep(0.01)
        # Let pytest start on the mutant, then send the signal.
        time.sleep(0.5)
        sweep.send_signal(stop)
        return sweep.wait(timeout=60)
    finally:
        if sweep.poll() is None:
            sweep.kill()
            sweep.wait()


@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGHUP])
def test_the_file_is_restored_when_the_sweep_is_terminated(
    project: Path,
    stop: signal.Signals,
) -> None:
    # What a closed terminal, a dropped SSH session, ``timeout`` and a
    # cancelled job send. A file left behind would be a query without its
    # workspace filter, with nothing in it that says so.
    before = (project / "store.py").read_bytes()
    _suite_that_waits_on_a_leak(project, seconds=60)

    assert _signalled_while_a_mutant_is_in_the_file(project, stop) == 128 + stop
    assert (project / "store.py").read_bytes() == before


def test_a_second_signal_does_not_interrupt_the_restore(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ``timeout`` and a closing terminal send two signals milliseconds
    # apart. The second must not abandon the write that puts the file back.
    store = project / "store.py"
    before = store.read_bytes()
    previous = {
        signum: signal.signal(signum, signal.SIG_DFL)
        for signum in (signal.SIGTERM, signal.SIGHUP)
    }
    calls = 0

    def terminated_on_a_mutant(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal calls
        calls += 1
        if calls == 1:  # the run before any mutation
            return subprocess.CompletedProcess(command, 0)
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(5)  # the first signal unwinds from here
        raise AssertionError("SIGTERM did not stop the sweep")

    real_write = Path.write_bytes

    def write_under_a_second_signal(self: Path, data: bytes) -> int:
        if data == before:
            os.kill(os.getpid(), signal.SIGHUP)
            time.sleep(0.05)  # a handler that still raises does so here
        return real_write(self, data)

    monkeypatch.setattr(subprocess, "run", terminated_on_a_mutant)
    monkeypatch.setattr(Path, "write_bytes", write_under_a_second_signal)
    try:
        with pytest.raises(SystemExit) as stopped:
            main(["store.py", "--", "test_store.py"])
        handlers_afterwards = {signum: signal.getsignal(signum) for signum in previous}
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)

    assert stopped.value.code == 128 + signal.SIGTERM
    assert store.read_bytes() == before
    # The command put back what it found, for whoever called it in process.
    assert set(handlers_afterwards.values()) == {signal.SIG_DFL}


def test_a_sweep_started_to_outlive_its_terminal_does(project: Path) -> None:
    # ``nohup`` is how a run of minutes is started; the hang-up it was told
    # to ignore must not end it.
    before = (project / "store.py").read_bytes()
    _suite_that_waits_on_a_leak(project, seconds=2)

    status = _signalled_while_a_mutant_is_in_the_file(project, signal.SIGHUP, ignore=True)

    # It ran to its end: one filter killed, the unprotected one survived.
    assert status == 1
    assert (project / "store.py").read_bytes() == before


def test_a_sweep_that_finds_no_filter_does_not_pass(
    project: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # "0 survived" of nothing would read as a clean result: a wrong
    # directory, or a mistyped column name.
    (project / "plain.py").write_text("def nothing():\n    return None\n")

    assert main(["plain.py", "--", "test_store.py"]) == 2
    assert main(["store.py", "--field", "workspce_id", "--", "test_store.py"]) == 2
    errors = capsys.readouterr().err
    assert errors.count("no workspace_id comparison to sweep") == 1
    assert errors.count("no workspce_id comparison to sweep") == 1

    with pytest.raises(RuntimeError, match="no workspace_id comparison to sweep"):
        sweep_workspace_filters([Path("plain.py")], _pytest("test_store.py"))


def test_a_run_that_cannot_start_exits_2_with_one_line(
    project: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Status 1 means "the tests ran and a filter is unprotected"; a mistyped
    # path or an allow-list that is refused must not be read as that.
    (project / "sweep.toml").write_text('[[equivalent]]\nmutant = "a"\n')

    assert main(["nosuchdir", "--", "test_store.py"]) == 2
    assert main(["stroe.py", "--", "test_store.py"]) == 2
    assert main(["store.py", "--allow", "sweep.toml", "--", "test_store.py"]) == 2
    assert main(["store.py", "--allow", "missing.toml", "--", "test_store.py"]) == 2
    assert main(["nosuchdir", "--list"]) == 2
    (project / "broken.py").write_text("def (:\n")
    assert main(["broken.py", "--", "test_store.py"]) == 2

    errors = capsys.readouterr().err.splitlines()
    assert len(errors) == 6
    assert all(line.startswith("error: ") for line in errors)
    assert "nosuchdir" in errors[0]
    assert "stroe.py" in errors[1]
    assert "has no reason" in errors[2]
    assert "missing.toml" in errors[3]


def test_the_same_filter_twice_in_one_function_gets_two_keys(tmp_path: Path) -> None:
    source = tmp_path / "queries.py"
    source.write_text(
        textwrap.dedent(
            '''
            class Service:
                def both(self, Model, workspace_id):
                    first = Model.workspace_id == workspace_id
                    second = Model.workspace_id == workspace_id
                    return first, second
            '''
        )
    )

    mutants, not_swept = find_workspace_filters([tmp_path])

    assert not_swept == []
    assert [mutant.key.split("::", 1)[1] for mutant in mutants] == [
        "Service.both::Model.workspace_id == workspace_id",
        "Service.both::Model.workspace_id == workspace_id#2",
    ]
    assert [mutant.replacement for mutant in mutants] == [
        "(Model.workspace_id == Model.workspace_id)"
    ] * 2


def test_a_filter_after_non_ascii_text_on_its_line_is_cut_out_exactly(
    tmp_path: Path,
) -> None:
    source = tmp_path / "queries.py"
    source.write_text(
        'def find(Model, workspace_id):\n'
        '    return "ґанок — їжак", (Model.workspace_id ==\n'
        '        workspace_id)\n',
        encoding="utf-8",
    )

    (mutant,), _not_swept = find_workspace_filters([source])

    stored = source.read_bytes()
    assert stored[mutant.start : mutant.end].decode() == (
        "Model.workspace_id ==\n        workspace_id"
    )
    assert mutant.text == "Model.workspace_id == workspace_id"
    assert mutant.line == 2


def test_the_command_line_fails_on_an_unexplained_survivor(
    project: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["store.py", "--", "test_store.py"]) == 1
    printed = capsys.readouterr().out
    assert "1 of 2 killed, 0 allowed, 1 survived" in printed
    assert f"unexplained survivor: {_COUNT_FILTER}" in printed

    (project / "sweep.toml").write_text(
        f'[[equivalent]]\nmutant = "{_COUNT_FILTER}"\nreason = "counted per caller above"\n'
    )
    assert main(["store.py", "--allow", "sweep.toml", "--", "test_store.py"]) == 0

    assert main(["store.py", "--list"]) == 0
    listed = capsys.readouterr().out.splitlines()[-3:]
    assert listed[:2] == [_LIST_FILTER, _COUNT_FILTER]
    assert listed[2].startswith("not swept: store.py:")
    assert listed[2].endswith(".workspace_id.in_(...)")


def test_filters_the_sweep_cannot_remove_are_reported_whatever_their_form(
    tmp_path: Path,
) -> None:
    source = tmp_path / "queries.py"
    source.write_text(
        textwrap.dedent(
            '''
            def guard(row, member_workspaces):
                if row.workspace_id not in member_workspaces:
                    raise LookupError

            def same(row, workspace_id):
                return workspace_id == getattr(row, "workspace_id")

            def core(table, workspace_id):
                return table.c["workspace_id"] == workspace_id

            async def load(session, Model, workspace_id, item_id):
                return await session.get(Model, {"id": item_id, "workspace_id": workspace_id})
            '''
        )
    )

    mutants, not_swept = find_workspace_filters([source])

    assert mutants == []
    assert [line.split(" ", 1)[0] for line in not_swept] == [
        f"{source.as_posix()}:3",
        f"{source.as_posix()}:7",
        f"{source.as_posix()}:10",
        f"{source.as_posix()}:13",
    ]


def test_the_command_line_can_fail_on_filters_it_did_not_sweep(
    project: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (project / "sweep.toml").write_text(
        f'[[equivalent]]\nmutant = "{_COUNT_FILTER}"\nreason = "counted per caller above"\n'
    )
    arguments = ["store.py", "--allow", "sweep.toml"]

    assert main([*arguments, "--", "test_store.py"]) == 0
    assert main([*arguments, "--fail-on-not-swept", "--", "test_store.py"]) == 1
    assert "not swept: store.py:" in capsys.readouterr().out
