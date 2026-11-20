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
import dataclasses
import importlib
import inspect
import pkgutil
import typing
from pathlib import Path
from types import GenericAlias, ModuleType
from typing import Any, TypeAliasType, get_args, get_origin, get_type_hints

from pydantic import BaseModel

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


def _record_fields(annotation: type) -> dict[str, object] | None:
    """The fields of a class that is its fields, or None for any other class.

    A Pydantic model (a contract DTO), a dataclass, a TypedDict, a NamedTuple.
    A model's fields come from ``model_fields``, where Pydantic has put a
    generic model's type arguments in (``Page[Row]``); the class annotations
    would still say ``list[T]``, and also name Pydantic's own attributes. A
    field naming a model declared further down the module stays a forward
    reference until the model is rebuilt, which ports modules, imported but
    never validated, leave to this rule. A name that still does not resolve
    leaves that one field unjudged, not the model.
    """

    if issubclass(annotation, BaseModel):
        if not annotation.__pydantic_complete__:
            annotation.model_rebuild(raise_errors=False)
        return {name: field.annotation for name, field in annotation.model_fields.items()}
    if (
        dataclasses.is_dataclass(annotation)
        or typing.is_typeddict(annotation)
        or (issubclass(annotation, tuple) and hasattr(annotation, "_fields"))
    ):
        return get_type_hints(annotation)
    return None


def hidden_erasure(annotation: object, seen: frozenset[object] = frozenset()) -> str | None:
    """Where an erased type hides one level down or deeper, or None.

    Wrapping a ``dict`` in a DTO or a dataclass with ``payload: Any`` is the
    first reaction to the rule; the field says no more than the dict did. The
    fields of Pydantic models, dataclasses, TypedDicts and NamedTuples are
    judged as the port's own types are, and so is the type a ``NewType``
    stands for.
    """

    if isinstance(annotation, TypeAliasType):
        if annotation in seen:
            return None
        return hidden_erasure(annotation.__value__, seen | {annotation})
    if isinstance(annotation, typing.NewType):
        supertype = annotation.__supertype__
        if erased_parts(supertype):
            return f"{annotation.__name__} is {_describe(supertype)}"
        return hidden_erasure(supertype, seen)
    if isinstance(annotation, type):
        if annotation in seen:
            return None
        try:
            fields = _record_fields(annotation)
        except Exception:  # noqa: BLE001 - an unresolvable field is not this rule's finding
            return None
        if fields is None:
            return None
        for name, field_type in fields.items():
            if get_origin(field_type) is typing.ClassVar:
                continue
            if erased_parts(field_type):
                return f"{annotation.__qualname__}.{name} is {_describe(field_type)}"
            found = hidden_erasure(field_type, seen | {annotation})
            if found is not None:
                return found
        return None
    arguments = annotation if isinstance(annotation, list) else get_args(annotation)
    for argument in arguments:
        found = hidden_erasure(argument, seen)
        if found is not None:
            return found
    return None


def _type_variables(annotation: object) -> set[typing.TypeVar]:
    if isinstance(annotation, typing.TypeVar):
        return {annotation}
    arguments = annotation if isinstance(annotation, list) else get_args(annotation)
    return {found for argument in arguments for found in _type_variables(argument)}


def _unbound(variable: typing.TypeVar) -> bool:
    return variable.__bound__ is None and not variable.__constraints__


def _describe(annotation: object) -> str:
    if isinstance(annotation, type):
        return annotation.__qualname__
    if isinstance(annotation, typing.NewType):
        return annotation.__name__
    return repr(annotation).replace("typing.", "").replace("collections.abc.", "")


def _judged(annotation: object) -> str | None:
    """Why ``annotation`` erases the value's type, or None; the caller's
    description of the type follows the verb."""

    if erased_parts(annotation):
        return ""
    hidden = hidden_erasure(annotation)
    return None if hidden is None else f" ({hidden})"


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
    # An abstract base class is a port too, written the older way.
    return [
        value
        for value in vars(module).values()
        if inspect.isclass(value)
        and value.__module__ == module.__name__
        and (typing.is_protocol(value) or inspect.isabstract(value))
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
        why = _judged(hints[attribute])
        if why is not None:
            report(protocol, f"{name}.{attribute} is typed {_describe(hints[attribute])}{why}")
    # A type variable of the port's own parameters is chosen by whoever
    # names the port (``Store[Note]``); one only a result names, nobody.
    port_variables = set(getattr(protocol, "__parameters__", ()))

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
        else:
            returned = function_hints["return"]
            why = _judged(returned)
            bound = port_variables | {
                variable
                for parameter, annotation in function_hints.items()
                if parameter != "return"
                for variable in _type_variables(annotation)
            }
            free = sorted(
                (
                    variable
                    for variable in _type_variables(returned)
                    if _unbound(variable) and variable not in bound
                ),
                key=repr,
            )
            if why is not None:
                report(function, f"{label} returns {_describe(returned)}{why}")
            elif free:
                report(
                    function,
                    f"{label} returns {_describe(returned)}, a type variable nothing binds",
                )
        if not check_parameters:
            continue
        for parameter, annotation in function_hints.items():
            if parameter == "return":
                continue
            why = _judged(annotation)
            if why is not None:
                report(function, f"{label} takes {parameter}: {_describe(annotation)}{why}")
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
