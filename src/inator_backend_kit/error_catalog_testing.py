"""Test helper: every application error code an application raises has an
HTTP catalog entry.

:func:`~inator_backend_kit.http_errors.make_application_error_handler` is
fail-closed: a code absent from the catalog, or registered under another
:class:`~inator_backend_kit.errors.ErrorKind` than the class that raised it,
answers the generic 500. That keeps unregistered messages private, but a
forgotten catalog entry then looks like a server fault: an upstream outage
reported as ``UnavailableError`` reaches the client as a 500 with no
``Retry-After`` instead of a 503 (cheatinator3000's icon route, 2026-10-13).

:func:`assert_application_error_catalog_complete` imports every module of an
application package, finds the codes its source passes to
:class:`~inator_backend_kit.errors.ApplicationError` classes and fails, naming
each ``file:line``, when one has no catalog entry or a different kind there::

    from inator_backend_kit.error_catalog_testing import (
        assert_application_error_catalog_complete,
    )
    from app.transport.application_errors import APPLICATION_ERROR_HTTP_CATALOG

    def test_every_raised_application_error_has_an_http_answer() -> None:
        assert_application_error_catalog_complete(
            "app", APPLICATION_ERROR_HTTP_CATALOG
        )

What it reads, resolving names through each module's real globals (aliases,
module attributes and module-level string constants all resolve):

- a call ``SomeError(code, message, ...)`` (or ``code=...``) of an
  ``ApplicationError`` class that keeps the base ``__init__``;
- in an ``ApplicationError`` subclass the package defines with its own
  ``__init__``: ``super().__init__(code, ...)`` and
  ``Base.__init__(self, code, ...)``. The code then belongs to that class and
  to its subclasses that keep that ``__init__``.

A code that is not a static string (an f-string, a parameter) cannot be
checked and is reported as such; give it a constant, or pass its module in
``exclude_modules`` with a test of its own. Codes raised only by the kit
itself (cursor errors, auth) are not the application's catalog and are not
read. Importing every module is the point (names resolve exactly); a module
that cannot be imported in the test process goes into ``exclude_modules``.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import textwrap
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import FunctionType, ModuleType
from typing import Any

from .errors import ApplicationError, ErrorKind
from .http_errors import ApplicationErrorHttpSpec


@dataclass(frozen=True, slots=True)
class RaisedApplicationError:
    """One place in the source that gives an application error its code.

    ``code`` is ``None`` when the code is not a static string.
    """

    code: str | None
    kind: ErrorKind
    error_class: str
    location: str


@dataclass(frozen=True, slots=True)
class ApplicationErrorCatalogProblem:
    """A raised code the HTTP handler would answer with the generic 500."""

    raised: RaisedApplicationError
    reason: str

    def __str__(self) -> str:
        code = self.raised.code if self.raised.code is not None else "<dynamic>"
        return (
            f"{self.raised.location}: {self.raised.error_class}({code!r}) "
            f"[{self.raised.kind.value}] {self.reason}"
        )


def _matches(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(f"{prefix}.")


def _package_modules(
    package: str,
    exclude_modules: tuple[str, ...],
) -> tuple[tuple[ModuleType, Path], ...]:
    root_module = importlib.import_module(package)
    root_file = getattr(root_module, "__file__", None)
    if root_file is None:
        raise ValueError(f"{package!r} is not a package with source files")
    root_path = Path(root_file)
    if root_path.name != "__init__.py":
        return ((root_module, root_path),)
    modules: list[tuple[ModuleType, Path]] = []
    for path in sorted(root_path.parent.rglob("*.py")):
        parts = list(path.relative_to(root_path.parent).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        if any(not part.isidentifier() for part in parts):
            continue
        name = ".".join((package, *parts))
        if any(_matches(name, prefix) for prefix in exclude_modules):
            continue
        try:
            module = importlib.import_module(name)
        except Exception as error:
            raise ImportError(
                f"cannot import {name} to read its application errors; "
                "pass it in exclude_modules if it cannot load in tests"
            ) from error
        modules.append((module, path))
    return tuple(modules)


_MISSING = object()


def _resolve(node: ast.AST, scope: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Name):
        value = scope.get(node.id, _MISSING)
        if value is _MISSING:
            builtins = scope.get("__builtins__")
            if isinstance(builtins, Mapping):
                return builtins.get(node.id, _MISSING)
            return getattr(builtins, node.id, _MISSING)
        return value
    if isinstance(node, ast.Attribute):
        owner = _resolve(node.value, scope)
        if owner is _MISSING:
            return _MISSING
        return getattr(owner, node.attr, _MISSING)
    return _MISSING


def _static_code(node: ast.AST, scope: Mapping[str, Any]) -> str | None:
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    value = _resolve(node, scope)
    return value if isinstance(value, str) else None


def _is_application_error_class(value: Any) -> bool:
    return isinstance(value, type) and issubclass(value, ApplicationError)


def _class_name(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def _code_argument(
    call: ast.Call,
    *,
    position: int | None,
    name: str = "code",
) -> ast.AST | None:
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    if (
        position is not None
        and len(call.args) > position
        and not any(isinstance(arg, ast.Starred) for arg in call.args[: position + 1])
    ):
        return call.args[position]
    return None


def _raises(
    code: str | None,
    errors: Iterable[type],
    location: str,
) -> list[RaisedApplicationError]:
    return [
        RaisedApplicationError(
            code=code,
            kind=cls.kind,
            error_class=_class_name(cls),
            location=location,
        )
        for cls in errors
    ]


@dataclass(frozen=True, slots=True)
class _Forwarder:
    """A function or class that passes one of its parameters on as a code."""

    parameter: str
    position: int | None
    errors: tuple[type, ...]


def _parameter(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    name: str,
    *,
    skip_first: bool,
) -> tuple[int | None, ast.AST | None] | None:
    """Call-site position and default of parameter ``name``, if it is one."""

    arguments = function.args
    positional = [*arguments.posonlyargs, *arguments.args]
    for index, argument in enumerate(positional):
        if argument.arg == name:
            defaults_start = len(positional) - len(arguments.defaults)
            default = (
                arguments.defaults[index - defaults_start]
                if index >= defaults_start
                else None
            )
            return (index - 1 if skip_first else index), default
    for argument, default in zip(
        arguments.kwonlyargs, arguments.kw_defaults, strict=True
    ):
        if argument.arg == name:
            return None, default
    return None


class _Reader:
    """Collects raised codes across one package; see the module docstring."""

    def __init__(self, package_root: Path) -> None:
        self.package_root = package_root
        self.found: list[RaisedApplicationError] = []
        self.forwarders: dict[int, tuple[Any, list[_Forwarder]]] = {}
        self.seen_classes: set[type] = set()

    def location(self, path: Path | str, line: int) -> str:
        path = Path(path)
        try:
            return f"{path.relative_to(self.package_root.parent)}:{line}"
        except ValueError:
            return f"{path}:{line}"

    def code_or_forward(
        self,
        argument: ast.AST | None,
        *,
        scope: Mapping[str, Any],
        errors: tuple[type, ...],
        function: ast.FunctionDef | ast.AsyncFunctionDef | None,
        target: Any,
        skip_first: bool,
        location: str,
        def_location: str,
    ) -> None:
        if (
            isinstance(argument, ast.Name)
            and function is not None
            and target is not None
        ):
            parameter = _parameter(function, argument.id, skip_first=skip_first)
            if parameter is not None:
                position, default = parameter
                self.forwarders.setdefault(id(target), (target, []))[1].append(
                    _Forwarder(argument.id, position, errors)
                )
                if default is not None:
                    self.found.extend(
                        _raises(_static_code(default, scope), errors, def_location)
                    )
                return
        code = None if argument is None else _static_code(argument, scope)
        self.found.extend(_raises(code, errors, location))

    def read_call_sites(self, module: ModuleType, path: Path, tree: ast.Module) -> None:
        scope = vars(module)

        def visit(node: ast.AST, function: Any, function_node: Any) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                    target = None
                    if isinstance(node, ast.Module):
                        candidate = scope.get(child.name)
                        if isinstance(candidate, FunctionType) and (
                            inspect.unwrap(candidate).__code__.co_firstlineno
                            <= child.lineno + len(child.decorator_list)
                        ):
                            target = candidate
                    visit(child, target, child)
                    continue
                if isinstance(child, ast.ClassDef):
                    visit(child, None, None)
                    continue
                if isinstance(child, ast.Call):
                    self.read_call(child, scope, path, function, function_node)
                visit(child, function, function_node)

        visit(tree, None, None)

    def read_call(
        self,
        call: ast.Call,
        scope: Mapping[str, Any],
        path: Path,
        function: Any,
        function_node: Any,
    ) -> None:
        target = _resolve(call.func, scope)
        if (
            _is_application_error_class(target)
            and target.__init__ is ApplicationError.__init__
        ):
            self.code_or_forward(
                _code_argument(call, position=0),
                scope=scope,
                errors=(target,),
                function=function_node,
                target=function,
                skip_first=False,
                location=self.location(path, call.lineno),
                def_location=self.location(
                    path, function_node.lineno if function_node else call.lineno
                ),
            )

    def read_forwarded_calls(
        self, module: ModuleType, path: Path, tree: ast.Module
    ) -> None:
        scope = vars(module)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target = _resolve(node.func, scope)
            entry = self.forwarders.get(id(target))
            if entry is None or entry[0] is not target:
                continue
            for forwarder in entry[1]:
                argument = _code_argument(
                    node, position=forwarder.position, name=forwarder.parameter
                )
                if argument is None:
                    continue
                self.found.extend(
                    _raises(
                        _static_code(argument, scope),
                        forwarder.errors,
                        self.location(path, node.lineno),
                    )
                )

    def read_defined_classes(self, module: ModuleType, path: Path) -> None:
        for value in vars(module).values():
            if (
                not _is_application_error_class(value)
                or value in self.seen_classes
                or value.__module__ != module.__name__
                or not isinstance(vars(value).get("__init__"), FunctionType)
            ):
                continue
            self.seen_classes.add(value)
            self.read_init(value, vars(value)["__init__"])

    def read_init(self, cls: type, init: FunctionType) -> None:
        source_lines, first_line = inspect.getsourcelines(init)
        tree = ast.parse(textwrap.dedent("".join(source_lines)))
        function_node = tree.body[0]
        assert isinstance(function_node, ast.FunctionDef | ast.AsyncFunctionDef)
        source = inspect.getsourcefile(init) or "<unknown>"
        scope = init.__globals__
        errors = tuple(_subclasses_sharing_init(cls))
        calls = 0
        for node in ast.walk(function_node):
            if not isinstance(node, ast.Call):
                continue
            if _is_super_init(node.func):
                argument = _code_argument(node, position=0)
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "__init__"
                and _is_application_error_class(_resolve(node.func.value, scope))
            ):
                argument = _code_argument(node, position=1)
            else:
                continue
            calls += 1
            self.code_or_forward(
                argument,
                scope=scope,
                errors=errors,
                function=function_node,
                target=cls,
                skip_first=True,
                location=self.location(source, first_line + node.lineno - 1),
                def_location=self.location(source, first_line),
            )
        if not calls:
            self.found.extend(_raises(None, errors, self.location(source, first_line)))


def _is_super_init(func: ast.AST) -> bool:
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "__init__"
        and isinstance(func.value, ast.Call)
        and isinstance(func.value.func, ast.Name)
        and func.value.func.id == "super"
    )


def _subclasses_sharing_init(cls: type) -> list[type]:
    shared = [cls]
    pending = list(cls.__subclasses__())
    while pending:
        subclass = pending.pop()
        if subclass.__init__ is cls.__init__:
            shared.append(subclass)
            pending.extend(subclass.__subclasses__())
    return shared


def find_raised_application_errors(
    package: str,
    *,
    exclude_modules: Iterable[str] = (),
) -> tuple[RaisedApplicationError, ...]:
    """Every place in ``package`` that gives an application error its code."""

    modules = _package_modules(package, tuple(exclude_modules))
    if not modules:
        return ()
    reader = _Reader(modules[0][1].parent)
    trees = [
        (module, path, ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        for module, path in modules
    ]
    for module, path, tree in trees:
        reader.read_call_sites(module, path, tree)
        reader.read_defined_classes(module, path)
    for module, path, tree in trees:
        reader.read_forwarded_calls(module, path, tree)
    return tuple(dict.fromkeys(reader.found))


def find_application_error_catalog_problems(
    package: str,
    catalog: Mapping[str, ApplicationErrorHttpSpec],
    *,
    exclude_modules: Iterable[str] = (),
) -> tuple[ApplicationErrorCatalogProblem, ...]:
    """Raised application errors the catalog would answer with a 500."""

    problems: list[ApplicationErrorCatalogProblem] = []
    for raised in find_raised_application_errors(
        package, exclude_modules=exclude_modules
    ):
        if raised.kind is ErrorKind.INTERNAL:
            reason = (
                "is the INTERNAL kind, which always answers 500; raise a "
                "semantic subclass"
            )
        elif raised.code is None:
            reason = "has no static code, so its catalog entry cannot be checked"
        elif raised.code not in catalog:
            reason = "has no HTTP catalog entry, so it answers 500"
        elif catalog[raised.code].kind is not raised.kind:
            reason = (
                f"is registered as {catalog[raised.code].kind.value}, a "
                "different kind, so it answers 500"
            )
        else:
            continue
        problems.append(ApplicationErrorCatalogProblem(raised=raised, reason=reason))
    return tuple(problems)


def assert_application_error_catalog_complete(
    package: str,
    catalog: Mapping[str, ApplicationErrorHttpSpec],
    *,
    exclude_modules: Iterable[str] = (),
) -> None:
    """Fail when ``package`` raises an application error the catalog would
    answer with the generic 500."""

    problems = find_application_error_catalog_problems(
        package, catalog, exclude_modules=exclude_modules
    )
    if problems:
        listing = "\n".join(f"  {problem}" for problem in problems)
        raise AssertionError(
            f"{len(problems)} application error(s) in {package} would answer "
            f"500:\n{listing}"
        )


__all__ = [
    "ApplicationErrorCatalogProblem",
    "RaisedApplicationError",
    "assert_application_error_catalog_complete",
    "find_application_error_catalog_problems",
    "find_raised_application_errors",
]
