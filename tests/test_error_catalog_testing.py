"""Contract: ``assert_application_error_catalog_complete`` fails exactly when an
application raises an error the fail-closed HTTP handler answers with 500.

Each test writes a small application package and checks what the helper
reports; the last test checks the helper's verdict against the real handler.
"""

from __future__ import annotations

import importlib
import itertools
import sys
from pathlib import Path
from textwrap import dedent

import httpx
import pytest
from fastapi import FastAPI

from inator_backend_kit.error_catalog_testing import (
    assert_application_error_catalog_complete,
    find_application_error_catalog_problems,
    find_raised_application_errors,
)
from inator_backend_kit.errors import ErrorKind
from inator_backend_kit.http_errors import (
    application_error_http_spec,
    install_application_error_handler,
)

_PACKAGE_NUMBERS = itertools.count()


@pytest.fixture
def package(tmp_path, monkeypatch):
    """Write modules into a fresh importable package; returns ``write``."""

    name = f"catalog_fixture_app_{next(_PACKAGE_NUMBERS)}"
    root = tmp_path / name
    root.mkdir()
    (root / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    def write(module: str, source: str) -> str:
        path = root.joinpath(*module.split(".")).with_suffix(".py")
        path.parent.mkdir(parents=True, exist_ok=True)
        for parent in path.relative_to(root).parents:
            init = root / parent / "__init__.py"
            if not init.exists():
                init.write_text("", encoding="utf-8")
        path.write_text(dedent(source), encoding="utf-8")
        return name

    yield write
    for module in [m for m in sys.modules if m == name or m.startswith(f"{name}.")]:
        del sys.modules[module]


def _catalog(**codes: ErrorKind):
    return {
        code.replace("__", "."): application_error_http_spec(kind)
        for code, kind in codes.items()
    }


def _codes(package_name: str) -> set[tuple[str | None, ErrorKind]]:
    return {
        (raised.code, raised.kind)
        for raised in find_raised_application_errors(package_name)
    }


def _where(package_name: str, module: str, needle: str) -> str:
    """``module.py:<line>`` of the first line of ``module`` containing ``needle``."""

    path = Path(importlib.import_module(f"{package_name}.{module}").__file__)
    lines = path.read_text(encoding="utf-8").splitlines()
    line = next(i for i, text in enumerate(lines, 1) if needle in text)
    return f"{module}.py:{line}"


def _raised_where(package_name: str) -> set[tuple[str | None, str, str]]:
    return {
        (r.code, r.error_class.rsplit(".", 1)[1], r.location.split("/", 1)[1])
        for r in find_raised_application_errors(package_name)
    }


def test_a_raised_code_without_a_catalog_entry_is_reported_with_its_location(
    package,
) -> None:
    name = package(
        "icons",
        """
        from inator_backend_kit import NotFoundError, UnavailableError

        def read(found):
            if not found:
                raise NotFoundError("icon.not_found", "Icon not found")
            raise UnavailableError("icon.unavailable", "Icon is unavailable")
        """,
    )

    problems = find_application_error_catalog_problems(
        name, _catalog(icon__not_found=ErrorKind.NOT_FOUND)
    )

    assert [(p.raised.code, p.raised.location) for p in problems] == [
        ("icon.unavailable", f"{name}/icons.py:7")
    ]
    assert "no HTTP catalog entry" in problems[0].reason
    with pytest.raises(AssertionError, match=r"icons\.py:7.*icon\.unavailable"):
        assert_application_error_catalog_complete(
            name, _catalog(icon__not_found=ErrorKind.NOT_FOUND)
        )


def test_a_complete_catalog_passes(package) -> None:
    name = package(
        "icons",
        """
        from inator_backend_kit import errors as kit_errors
        from inator_backend_kit.errors import UnavailableError as Down

        ICON_DOWN = "icon.unavailable"

        def read():
            raise Down(ICON_DOWN, "Icon is unavailable")

        def lookup():
            raise kit_errors.NotFoundError(code="icon.not_found", message="Gone")
        """,
    )

    assert _codes(name) == {
        ("icon.unavailable", ErrorKind.UNAVAILABLE),
        ("icon.not_found", ErrorKind.NOT_FOUND),
    }
    assert_application_error_catalog_complete(
        name,
        _catalog(
            icon__unavailable=ErrorKind.UNAVAILABLE,
            icon__not_found=ErrorKind.NOT_FOUND,
        ),
    )


def test_a_code_registered_under_another_kind_is_reported(package) -> None:
    name = package(
        "icons",
        """
        from inator_backend_kit import UnavailableError

        def read():
            raise UnavailableError("icon.unavailable", "Icon is unavailable")
        """,
    )

    problems = find_application_error_catalog_problems(
        name, _catalog(icon__unavailable=ErrorKind.NOT_FOUND)
    )

    assert len(problems) == 1
    assert "registered as not_found" in problems[0].reason


def test_subclasses_with_their_own_init_contribute_their_codes(package) -> None:
    name = package(
        "errors",
        """
        from inator_backend_kit import ConflictError, NotFoundError
        from inator_backend_kit.errors import UnavailableError as KitUnavailable

        class SessionNotFound(NotFoundError):
            def __init__(self) -> None:
                super().__init__("session.not_found", "Session not found")

        class ArchivedSessionNotFound(SessionNotFound):
            pass

        class ServiceDown(KitUnavailable):
            def __init__(self, detail: str) -> None:
                KitUnavailable.__init__(self, "service.down", detail)

        class Busy(ConflictError):
            def __init__(self, code: str = "busy.default") -> None:
                super().__init__(code, "Busy")
        """,
    )
    package(
        "use",
        f"""
        from {name}.errors import Busy, SessionNotFound

        def fail():
            raise SessionNotFound()

        def busy():
            raise Busy("busy.upload")

        def idle():
            raise Busy()
        """,
    )

    raised = find_raised_application_errors(name)

    assert {(r.code, r.error_class.rsplit(".", 1)[1]) for r in raised} == {
        ("session.not_found", "SessionNotFound"),
        ("session.not_found", "ArchivedSessionNotFound"),
        ("service.down", "ServiceDown"),
        ("busy.default", "Busy"),
        ("busy.upload", "Busy"),
    }


def test_a_code_forwarded_through_an_inherited_init_is_read_at_each_call(
    package,
) -> None:
    name = package(
        "errors",
        """
        from inator_backend_kit import ConflictError, NotFoundError
        from inator_backend_kit.errors import ErrorKind

        class Busy(ConflictError):
            def __init__(self, code, message="Busy"):
                super().__init__(code, message)

        class UploadBusy(Busy):
            pass

        class Gone(Busy):
            kind = ErrorKind.NOT_FOUND

        class Coded:
            def __init__(self, code, message="Missing"):
                NotFoundError.__init__(self, code, message)

        class ItemMissing(Coded, NotFoundError):
            pass

        class FixedCode:
            def __init__(self):
                NotFoundError.__init__(self, "fixed.missing", "Missing")

        class FixedMissing(FixedCode, NotFoundError):
            pass

        class Upload(UploadBusy):
            def __init__(self):
                super().__init__("upload.busy", "Upload busy")
        """,
    )
    package(
        "use",
        f"""
        from {name}.errors import Busy, FixedMissing, ItemMissing, Upload, UploadBusy

        ARGS = ("x.starred",)
        KW = {{"code": "x.kw"}}

        def fail():
            raise UploadBusy("busy.upload")

        def conflict():
            raise Busy("x.conflict")

        def missing():
            raise ItemMissing("item.missing")

        def unpacked():
            raise Busy(*ARGS)

        def unpacked_keywords():
            raise Busy(**KW)

        def upload():
            raise Upload()

        def fixed():
            raise FixedMissing()
        """,
    )

    assert _raised_where(name) == {
        ("busy.upload", "UploadBusy", _where(name, "use", "UploadBusy(")),
        ("x.conflict", "Busy", _where(name, "use", '"x.conflict"')),
        ("item.missing", "ItemMissing", _where(name, "use", "ItemMissing(")),
        (None, "Busy", _where(name, "use", "Busy(*ARGS)")),
        (None, "Busy", _where(name, "use", "Busy(**KW)")),
        ("upload.busy", "Upload", _where(name, "errors", '"upload.busy"')),
        ("fixed.missing", "FixedMissing", _where(name, "use", "FixedMissing()")),
    }
    kinds = {
        (r.error_class.rsplit(".", 1)[1], r.kind)
        for r in find_raised_application_errors(name)
    }
    assert kinds == {
        ("UploadBusy", ErrorKind.CONFLICT),
        ("Busy", ErrorKind.CONFLICT),
        ("ItemMissing", ErrorKind.NOT_FOUND),
        ("Upload", ErrorKind.CONFLICT),
        ("FixedMissing", ErrorKind.NOT_FOUND),
    }


def test_a_factory_into_a_forwarding_init_and_a_chain_of_factories_are_read(
    package,
) -> None:
    name = package(
        "errors",
        """
        from inator_backend_kit import ConflictError

        class Busy(ConflictError):
            def __init__(self, code, message="Busy", *, retry_after=None):
                super().__init__(code, message)

        def very_busy(message, code="busy.very"):
            return busy(code)

        def busy(code="busy.default"):
            return Busy(code, "Busy")
        """,
    )
    # The callers sort before the factories, and very_busy is defined above
    # busy, so no single reading order meets each forwarder before its callers.
    package(
        "a_use",
        f"""
        from {name}.errors import busy, very_busy

        ARGS = ("m", "x.starred")
        KW = {{"code": "x.kw"}}

        def fail():
            raise busy("busy.a")

        def chained():
            raise very_busy("m", code="busy.chained")

        def unpacked():
            raise very_busy(*ARGS)

        def unpacked_keywords():
            raise very_busy("m", **KW)
        """,
    )

    assert _raised_where(name) == {
        ("busy.default", "Busy", _where(name, "errors", "def busy(")),
        ("busy.very", "Busy", _where(name, "errors", "def very_busy(")),
        ("busy.a", "Busy", _where(name, "a_use", '"busy.a"')),
        ("busy.chained", "Busy", _where(name, "a_use", '"busy.chained"')),
        (None, "Busy", _where(name, "a_use", "very_busy(*ARGS)")),
        (None, "Busy", _where(name, "a_use", "**KW)")),
    }
    assert_application_error_catalog_complete(
        f"{name}.errors",
        _catalog(
            busy__default=ErrorKind.CONFLICT,
            busy__very=ErrorKind.CONFLICT,
        ),
    )


def test_a_factory_that_forwards_its_code_parameter_reports_every_caller(
    package,
) -> None:
    name = package(
        "errors",
        """
        from inator_backend_kit import UnavailableError

        def replay_unavailable(message, *, code="replay.unavailable"):
            return UnavailableError(code, message)

        def wrapped(code, message):
            return UnavailableError(code, message)
        """,
    )
    package(
        "replays",
        f"""
        from {name} import errors

        def read(size):
            if size:
                raise errors.replay_unavailable("Too big", code="replay.limit")
            raise errors.wrapped("replay.integrity", "Broken")
        """,
    )

    assert _codes(name) == {
        ("replay.unavailable", ErrorKind.UNAVAILABLE),
        ("replay.limit", ErrorKind.UNAVAILABLE),
        ("replay.integrity", ErrorKind.UNAVAILABLE),
    }
    problems = find_application_error_catalog_problems(
        name,
        _catalog(
            replay__unavailable=ErrorKind.UNAVAILABLE,
            replay__integrity=ErrorKind.UNAVAILABLE,
        ),
    )
    assert [(p.raised.code, p.raised.location) for p in problems] == [
        ("replay.limit", f"{name}/replays.py:6")
    ]


def test_a_dynamic_code_and_the_internal_base_class_are_reported(package) -> None:
    name = package(
        "errors",
        """
        from inator_backend_kit import ApplicationError, NotFoundError

        def missing(kind):
            return NotFoundError(f"{kind}.not_found", "Not found")

        def broken():
            return ApplicationError("broken", "Broken")
        """,
    )

    reasons = {
        problem.raised.code: problem.reason
        for problem in find_application_error_catalog_problems(
            name, _catalog(broken=ErrorKind.INVALID_INPUT)
        )
    }

    assert set(reasons) == {None, "broken"}
    assert "no static code" in reasons[None]
    assert "INTERNAL" in reasons["broken"]


def test_a_module_that_cannot_import_is_named_and_can_be_excluded(package) -> None:
    name = package(
        "settings",
        """
        raise RuntimeError("DATABASE_URL is required")
        """,
    )
    package(
        "icons",
        """
        from inator_backend_kit import UnavailableError

        def read():
            raise UnavailableError("icon.unavailable", "Icon is unavailable")
        """,
    )

    with pytest.raises(ImportError, match=rf"{name}\.settings"):
        find_raised_application_errors(name)
    assert _codes_excluding(name, f"{name}.settings") == {
        ("icon.unavailable", ErrorKind.UNAVAILABLE)
    }


def _codes_excluding(name: str, excluded: str) -> set[tuple[str | None, ErrorKind]]:
    return {
        (raised.code, raised.kind)
        for raised in find_raised_application_errors(name, exclude_modules=[excluded])
    }


@pytest.mark.asyncio
async def test_the_verdict_matches_the_real_http_handler(package) -> None:
    name = package(
        "errors",
        """
        from inator_backend_kit import NotFoundError, UnavailableError

        def errors():
            return [
                NotFoundError("item.not_found", "Item not found"),
                UnavailableError("item.unavailable", "Item is unavailable"),
                UnavailableError("item.mismatched", "Item is mismatched"),
            ]
        """,
    )
    catalog = _catalog(
        item__not_found=ErrorKind.NOT_FOUND,
        item__mismatched=ErrorKind.CONFLICT,
    )
    reported = {
        problem.raised.code
        for problem in find_application_error_catalog_problems(name, catalog)
    }

    app = FastAPI()
    install_application_error_handler(app, catalog=catalog)
    raised = __import__(f"{name}.errors", fromlist=["errors"]).errors()

    @app.get("/raise/{index}")
    def raise_error(index: int):
        raise raised[index]

    answered_500 = set()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for index, error in enumerate(raised):
            if (await client.get(f"/raise/{index}")).status_code == 500:
                answered_500.add(error.code)
    assert reported == answered_500 == {"item.unavailable", "item.mismatched"}


def test_locations_keep_the_package_prefix_whatever_the_file_order(package) -> None:
    name = package("Legacy.notes", "")
    package(
        "items",
        """
        from inator_backend_kit import NotFoundError

        def read():
            raise NotFoundError("item.not_found", "Item not found")
        """,
    )

    assert [r.location for r in find_raised_application_errors(name)] == [
        f"{name}/items.py:5"
    ]
