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
  ``Base.__init__(self, code, ...)``. A fixed code belongs to that class and
  to its subclasses that keep that ``__init__``;
- an ``__init__`` (its own, inherited, or from a mixin) or a module-level
  function that passes one of its parameters on as the code: the code each
  call passes, or the parameter's default where a call omits it, belongs to
  the class actually called.

A code that is not a static string (an f-string, a variable, a call with
``*args``/``**kwargs`` that may carry it, an ``__init__`` without Python
source) cannot be checked and is reported as such; give it a constant, or
pass its module in ``exclude_modules`` with a test of its own.

Not seen at all: a class reached through a name that is not a module global
or a module attribute, such as ``cls(...)`` in a classmethod,
``type(self)(...)``, a local alias or ``(A if x else B)(...)``. Call such
classes by their module-level name where their code should be checked.
Codes raised only by the kit itself (cursor errors, auth) are not the
application's catalog and are not read. Importing every module is the point
(names resolve exactly), so the test needs the environment the application's
settings read at import (``DATABASE_URL`` and the like); a module that still
cannot be imported in the test process goes into ``exclude_modules``.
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
) -> tuple[Path, tuple[tuple[ModuleType, Path], ...]]:
    root_module = importlib.import_module(package)
    root_file = getattr(root_module, "__file__", None)
    if root_file is None:
        raise ValueError(f"{package!r} is not a package with source files")
    root_path = Path(root_file)
    if root_path.name != "__init__.py":
        return root_path.parent, ((root_module, root_path),)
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
    return root_path.parent, tuple(modules)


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


def _has_unpacking(call: ast.Call) -> bool:
    return any(isinstance(arg, ast.Starred) for arg in call.args) or any(
        keyword.arg is None for keyword in call.keywords
    )


@dataclass(frozen=True, slots=True)
class _Forwarder:
    """A module-level function that passes one of its parameters on as a code."""

    parameter: str
    position: int | None
    errors: tuple[type, ...]


@dataclass(frozen=True, slots=True)
class _InitCode:
    """One code an ``__init__`` ends up passing to ``ApplicationError``.

    With ``parameter`` set, the code is that parameter of the ``__init__``
    (``position`` at the call site, ``self`` not counted): the class's
    callers decide it, and ``default`` is what it is when they omit it.
    """

    code: str | None
    location: str
    parameter: str | None = None
    position: int | None = None
    default: str | None = None
    has_default: bool = False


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


def _init_owner(cls: type, after: type | None = None) -> type:
    """The class in ``cls``'s MRO (after ``after``) whose ``__init__`` runs."""

    mro = cls.__mro__
    start = 0 if after is None else mro.index(after) + 1
    return next(c for c in mro[start:] if "__init__" in vars(c))


@dataclass(frozen=True, slots=True)
class _CallContext:
    """Where a call is: its module globals, file and enclosing function."""

    scope: Mapping[str, Any]
    path: Path
    function: Any
    function_node: ast.FunctionDef | ast.AsyncFunctionDef | None


class _Reader:
    """Collects raised codes across one package; see the module docstring."""

    def __init__(self, package_root: Path) -> None:
        self.package_root = package_root
        self.found: list[RaisedApplicationError] = []
        self.forwarders: dict[int, tuple[Any, list[_Forwarder]]] = {}
        self.defined: set[type] = set()
        self.changed = False
        self.init_cache: dict[tuple[type, type], tuple[_InitCode, ...] | None] = {}

    def location(self, path: Path | str, line: int) -> str:
        path = Path(path)
        try:
            return f"{path.relative_to(self.package_root.parent)}:{line}"
        except ValueError:
            return f"{path}:{line}"

    def record(self, code: str | None, errors: Iterable[type], location: str) -> None:
        self.found.extend(_raises(code, errors, location))

    def add_forwarder(self, function: Any, forwarder: _Forwarder) -> bool:
        entry = self.forwarders.setdefault(id(function), (function, []))
        if forwarder in entry[1]:
            return False
        entry[1].append(forwarder)
        self.changed = True
        return True

    # Calls, read with the enclosing module-level function in view: a code
    # that is one of that function's parameters makes the function a
    # forwarder, and its own callers decide the code.

    def read_calls(self, module: ModuleType, path: Path, tree: ast.Module) -> None:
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
                    visit(child, target, child if target is not None else None)
                    continue
                if isinstance(child, ast.ClassDef):
                    visit(child, None, None)
                    continue
                if isinstance(child, ast.Call):
                    self.read_call(
                        child, _CallContext(scope, path, function, function_node)
                    )
                visit(child, function, function_node)

        visit(tree, None, None)

    def read_call(self, call: ast.Call, context: _CallContext) -> None:
        target = _resolve(call.func, context.scope)
        location = self.location(context.path, call.lineno)
        entry = self.forwarders.get(id(target))
        if entry is not None and entry[0] is target:
            for forwarder in tuple(entry[1]):
                self.read_code_argument(
                    call,
                    forwarder.parameter,
                    forwarder.position,
                    errors=forwarder.errors,
                    context=context,
                    location=location,
                )
        if not _is_application_error_class(target):
            return
        if target.__init__ is ApplicationError.__init__:
            self.read_code_argument(
                call,
                "code",
                0,
                errors=(target,),
                context=context,
                location=location,
                missing_is_unreadable=True,
            )
            return
        owner = _init_owner(target)
        codes = self.init_codes(owner, target)
        fixed_codes_read = owner in self.defined
        if codes is None or (not codes and not fixed_codes_read):
            self.record(None, (target,), location)
            return
        for init_code in codes:
            if init_code.parameter is None:
                if not fixed_codes_read:
                    self.record(init_code.code, (target,), location)
                continue
            self.read_code_argument(
                call,
                init_code.parameter,
                init_code.position,
                errors=(target,),
                context=context,
                location=location,
                default=init_code.default,
                has_default=init_code.has_default,
            )

    def read_code_argument(
        self,
        call: ast.Call,
        parameter: str,
        position: int | None,
        *,
        errors: tuple[type, ...],
        context: _CallContext,
        location: str,
        default: str | None = None,
        has_default: bool = False,
        missing_is_unreadable: bool = False,
    ) -> None:
        """Record the code ``call`` passes as ``parameter``."""

        argument = _code_argument(call, position=position, name=parameter)
        if argument is None:
            if _has_unpacking(call) or missing_is_unreadable:
                self.record(None, errors, location)
            elif has_default:
                self.record(default, errors, location)
            return
        if isinstance(argument, ast.Name) and context.function_node is not None:
            found = _parameter(context.function_node, argument.id, skip_first=False)
            if found is not None:
                own_position, own_default = found
                if (
                    self.add_forwarder(
                        context.function, _Forwarder(argument.id, own_position, errors)
                    )
                    and own_default is not None
                ):
                    self.record(
                        _static_code(own_default, context.scope),
                        errors,
                        self.location(context.path, context.function_node.lineno),
                    )
                return
        self.record(_static_code(argument, context.scope), errors, location)

    # Application error classes the package defines with an __init__ of
    # their own: their fixed codes belong to the class and to the subclasses
    # that keep that __init__; forwarded codes are read at each call.

    def read_defined_classes(self, module: ModuleType) -> None:
        for value in vars(module).values():
            if (
                not _is_application_error_class(value)
                or value in self.defined
                or value.__module__ != module.__name__
                or "__init__" not in vars(value)
            ):
                continue
            self.defined.add(value)
            codes = self.init_codes(value, value)
            errors = tuple(_subclasses_sharing_init(value))
            if codes is None or not codes:
                self.found.extend(_raises(None, errors, self.class_location(value)))
                continue
            for init_code in codes:
                if init_code.parameter is None:
                    self.found.extend(
                        _raises(init_code.code, errors, init_code.location)
                    )

    def class_location(self, cls: type) -> str:
        try:
            _lines, line = inspect.getsourcelines(cls)
            return self.location(inspect.getsourcefile(cls) or "<unknown>", line)
        except OSError, TypeError:
            return _class_name(cls)

    def init_codes(self, owner: type, cls: type) -> tuple[_InitCode, ...] | None:
        """What ``owner.__init__`` passes on as codes when ``cls`` is built.

        ``None`` when the ``__init__`` cannot be read (no Python source).
        """

        key = (owner, cls)
        if key in self.init_cache:
            return self.init_cache[key]
        self.init_cache[key] = None  # a cycle reads as unreadable
        init = vars(owner).get("__init__")
        try:
            if not isinstance(init, FunctionType):
                raise TypeError
            source_lines, first_line = inspect.getsourcelines(init)
            source = inspect.getsourcefile(init) or "<unknown>"
        except OSError, TypeError:
            return None
        function_node = ast.parse(textwrap.dedent("".join(source_lines))).body[0]
        assert isinstance(function_node, ast.FunctionDef | ast.AsyncFunctionDef)
        scope = init.__globals__
        codes: list[_InitCode] = []
        for node in ast.walk(function_node):
            if not isinstance(node, ast.Call):
                continue
            if _is_super_init(node.func):
                if owner not in cls.__mro__:
                    continue
                next_owner = _init_owner(cls, after=owner)
                offset = 0
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "__init__":
                base = _resolve(node.func.value, scope)
                if not _is_application_error_class(base):
                    continue
                next_owner = _init_owner(base)
                offset = 1
            else:
                continue
            location = self.location(source, first_line + node.lineno - 1)
            if next_owner is ApplicationError:
                targets = [_InitCode(None, location, "code", 0)]
            else:
                nested = self.init_codes(next_owner, cls)
                if nested is None:
                    codes.append(_InitCode(None, location))
                    continue
                targets = list(nested)
            for target in targets:
                if target.parameter is None:
                    codes.append(target)
                    continue
                position = None if target.position is None else target.position + offset
                argument = _code_argument(
                    node, position=position, name=target.parameter
                )
                if argument is None:
                    if _has_unpacking(node):
                        codes.append(_InitCode(None, location))
                    elif target.has_default:
                        codes.append(_InitCode(target.default, location))
                    continue
                parameter = (
                    _parameter(function_node, argument.id, skip_first=True)
                    if isinstance(argument, ast.Name)
                    else None
                )
                if parameter is None:
                    codes.append(_InitCode(_static_code(argument, scope), location))
                    continue
                own_position, default = parameter
                codes.append(
                    _InitCode(
                        None,
                        location,
                        argument.id,
                        own_position,
                        None if default is None else _static_code(default, scope),
                        default is not None,
                    )
                )
        self.init_cache[key] = tuple(codes)
        return self.init_cache[key]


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

    package_root, modules = _package_modules(package, tuple(exclude_modules))
    reader = _Reader(package_root)
    trees = [
        (module, path, ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        for module, path in modules
    ]
    for module, _path, _tree in trees:
        reader.read_defined_classes(module)
    # A forwarder found in one round has callers that the next round reads;
    # forwarders only accumulate, so the rounds end.
    reader.changed = True
    while reader.changed:
        reader.changed = False
        for module, path, tree in trees:
            reader.read_calls(module, path, tree)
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
