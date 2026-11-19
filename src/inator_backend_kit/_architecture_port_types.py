"""Ports that erase their types: the engine behind ``find_port_type_violations``.

Unlike the lexical scanners, this check imports the ports package and reads
the resolved annotations, because type aliases and forward references only
say what they mean once evaluated. Ports are pure Protocol modules, so the
import is as safe as the pure-import check applications already run.
"""

from __future__ import annotations

import annotationlib
import collections.abc as abc
import contextlib
import importlib
import inspect
import pkgutil
import typing
from pathlib import Path
from types import GenericAlias, ModuleType
from typing import Any, TypeAliasType, get_args, get_origin, get_type_hints

from .architecture_testing import ArchitectureViolation

_RULE = "port-erased-type"
# A generic without parameters is a generic of Any: a container of Any, a
# callable taking and returning Any, an awaitable of Any, any class.
_BARE_CONTAINERS: frozenset[object] = frozenset(
    {
        type,
        abc.Callable,
        abc.Awaitable,
        abc.Coroutine,
        abc.Generator,
        abc.AsyncGenerator,
        contextlib.AbstractContextManager,
        contextlib.AbstractAsyncContextManager,
        dict,
        list,
        set,
        frozenset,
        tuple,
        abc.Mapping,
        abc.MutableMapping,
        abc.Sequence,
        abc.MutableSequence,
        abc.Iterable,
        abc.Iterator,
        abc.Collection,
        abc.Set,
        abc.MutableSet,
        abc.AsyncIterable,
        abc.AsyncIterator,
    }
)


def _is_bare_container(annotation: object) -> bool:
    try:
        if annotation in _BARE_CONTAINERS:
            return True
    except TypeError:  # an unhashable annotation is never a bare class
        return False
    # typing.Dict, typing.List, ... used without parameters; tuple[()] is
    # the empty tuple, a precise type, and a types.GenericAlias.
    return (
        get_origin(annotation) in _BARE_CONTAINERS
        and not get_args(annotation)
        and not isinstance(annotation, GenericAlias)
    )


def erased_parts(annotation: object, seen: frozenset[object] = frozenset()) -> list[object]:
    """The parts of ``annotation`` that say nothing about the value's shape."""
    if annotation is object or annotation is Any:
        return [annotation]
    if isinstance(annotation, TypeAliasType):
        # A recursive alias (a JSON value) refers to itself; walk it once.
        if annotation in seen:
            return []
        return erased_parts(annotation.__value__, seen | {annotation})
    if _is_bare_container(annotation):
        return [annotation]
    if isinstance(annotation, list):  # the parameter list of a Callable
        return [part for argument in annotation for part in erased_parts(argument, seen)]
    return [part for argument in get_args(annotation) for part in erased_parts(argument, seen)]


def _describe(annotation: object) -> str:
    if isinstance(annotation, type):
        return annotation.__qualname__
    return repr(annotation).replace("typing.", "").replace("collections.abc.", "")


def _modules(package: str) -> list[ModuleType]:
    root = importlib.import_module(package)
    modules = [root]
    for info in pkgutil.walk_packages(getattr(root, "__path__", []), f"{package}."):
        modules.append(importlib.import_module(info.name))
    return modules


def _source_root(package: str) -> Path:
    top = importlib.import_module(package.split(".", 1)[0])
    location = Path(inspect.getfile(top))
    return location.parent.parent if location.name == "__init__.py" else location.parent


def _location(target: object, fallback: object, *, root: Path) -> tuple[str, int]:
    for candidate in (target, fallback):
        try:
            path = Path(inspect.getsourcefile(candidate) or "")  # type: ignore[arg-type]
            _lines, line = inspect.getsourcelines(candidate)  # type: ignore[arg-type]
        except (OSError, TypeError):
            continue
        try:
            path = path.resolve().relative_to(root.resolve())
        except ValueError:
            pass
        return path.as_posix(), line
    return "<unknown>", 0


def _protocols(module: ModuleType) -> list[type]:
    return [
        value
        for value in vars(module).values()
        if inspect.isclass(value)
        and value.__module__ == module.__name__
        and typing.is_protocol(value)
    ]


def _member_function(member: object) -> Any:
    if isinstance(member, property):
        return member.fget
    if isinstance(member, (staticmethod, classmethod)):
        return member.__func__
    return member


def _protocol_violations(
    protocol: type,
    *,
    root: Path,
    check_parameters: bool,
) -> list[ArchitectureViolation]:
    violations: list[ArchitectureViolation] = []
    name = protocol.__qualname__

    def report(target: object, message: str) -> None:
        path, line = _location(target, protocol, root=root)
        violations.append(ArchitectureViolation(path, line, _RULE, message))

    try:
        own = annotationlib.get_annotations(protocol, format=annotationlib.Format.FORWARDREF)
        hints = get_type_hints(protocol)
    except Exception as exc:  # noqa: BLE001 - any failure is a finding, not a crash
        report(protocol, f"{name}: annotations cannot be resolved ({type(exc).__name__}: {exc})")
        own, hints = {}, {}
    for attribute in own:
        if attribute.startswith("_") or attribute not in hints:
            continue
        erased = erased_parts(hints[attribute])
        if erased:
            report(protocol, f"{name}.{attribute} is typed {_describe(hints[attribute])}")

    for member_name, member in vars(protocol).items():
        if member_name.startswith("_"):
            continue
        function = _member_function(member)
        if not inspect.isfunction(function):
            continue
        label = f"{name}.{member_name}()"
        try:
            function_hints = get_type_hints(function)
        except Exception as exc:  # noqa: BLE001
            report(function, f"{label}: annotations cannot be resolved ({type(exc).__name__}: {exc})")
            continue
        if "return" not in function_hints:
            report(function, f"{label} declares no return type")
        elif erased_parts(function_hints["return"]):
            report(function, f"{label} returns {_describe(function_hints['return'])}")
        if not check_parameters:
            continue
        for parameter, annotation in function_hints.items():
            if parameter != "return" and erased_parts(annotation):
                report(function, f"{label} takes {parameter}: {_describe(annotation)}")
    return violations


def find_port_type_violations(
    package: str,
    *,
    check_parameters: bool = False,
) -> tuple[ArchitectureViolation, ...]:
    root = _source_root(package)
    violations: list[ArchitectureViolation] = []
    checked = 0
    for module in _modules(package):
        for protocol in _protocols(module):
            checked += 1
            violations.extend(
                _protocol_violations(protocol, root=root, check_parameters=check_parameters)
            )
    if not checked:
        # A renamed ports package, or ports that stopped being Protocols,
        # would otherwise pass while checking nothing.
        raise ValueError(f"port type package {package!r} defines no Protocol")
    return tuple(sorted(set(violations)))
