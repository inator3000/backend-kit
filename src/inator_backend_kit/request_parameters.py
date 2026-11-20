"""Refuse request parameters whose validation FastAPI would silently drop.

FastAPI keeps the metadata of an ``Annotated`` parameter only when the
FastAPI marker is inside the ``Annotated`` too. With the marker as the
default, ``q: Name128 = Query()``, it reads the type and drops every other
item: the kit's length bound, its character policy (NUL, lone surrogates),
``BoundedDate``, ``IanaTimezoneName``. The parameter then accepts anything,
and the bad value fails later, in the database or in date arithmetic, as a
500. The spellings ``Annotated[Name128, Query()]`` and a bare ``q: Name128``
keep it. The broken one reads right in review and passes on SQLite, so
``setup_inator_app`` refuses it when it starts.
"""

from __future__ import annotations

import inspect
import typing
from collections.abc import Callable, Iterable, Iterator
from typing import Annotated, Any

from fastapi import FastAPI, params
from fastapi.routing import APIRoute


def _annotation_metadata(annotation: Any) -> tuple[Any, ...]:
    # A PEP 695 alias (`type Name = Annotated[...]`) stands for its value.
    while isinstance(annotation, typing.TypeAliasType):
        annotation = annotation.__value__
    if typing.get_origin(annotation) is not Annotated:
        return ()
    return tuple(annotation.__metadata__)


def _calls(route: APIRoute) -> Iterator[Callable[..., Any]]:
    pending = [route.dependant]
    seen: set[int] = set()
    while pending:
        dependant = pending.pop()
        call = dependant.call
        if call is not None and id(call) not in seen:
            seen.add(id(call))
            yield call
        pending.extend(dependant.dependencies)


def _parameters(call: Callable[..., Any]) -> Iterator[tuple[str, Any, Any]]:
    target = call
    if not (inspect.isfunction(target) or inspect.ismethod(target)):
        target = getattr(call, "__call__", call)
    try:
        signature = inspect.signature(call)
        hints = typing.get_type_hints(target, include_extras=True)
    except (NameError, TypeError, ValueError):
        return
    for name, parameter in signature.parameters.items():
        yield name, hints.get(name, parameter.annotation), parameter.default


def find_dropped_parameter_metadata(
    routes: FastAPI | Iterable[Any],
) -> tuple[str, ...]:
    """Name every parameter whose validation FastAPI drops.

    Returns ``"METHOD /path: name"`` entries for a route or dependency
    parameter annotated ``Annotated[T, <validation>]`` whose default is a
    FastAPI marker (``Query()``, ``Header()``, ``Path()``, ``Cookie()``,
    ``Form()``, ``Body()``).
    """

    if isinstance(routes, FastAPI):
        routes = routes.routes
    found: list[str] = []
    for route in routes:
        if not isinstance(route, APIRoute):
            continue
        methods = ",".join(sorted(route.methods or ()))
        for call in _calls(route):
            for name, annotation, default in _parameters(call):
                if not isinstance(default, (params.Param, params.Body)):
                    continue
                # A pydantic ``Field(max_length=...)`` is dropped as well; only
                # a FastAPI marker in the type is not validation of its own.
                dropped = [
                    item
                    for item in _annotation_metadata(annotation)
                    if not isinstance(item, (params.Param, params.Body))
                ]
                if dropped:
                    owner = getattr(call, "__qualname__", repr(call))
                    found.append(f"{methods} {route.path}: {name} ({owner})")
    return tuple(dict.fromkeys(found))


def require_parameter_metadata_kept(routes: FastAPI | Iterable[Any]) -> None:
    """Raise ``RuntimeError`` if :func:`find_dropped_parameter_metadata` finds any."""

    found = find_dropped_parameter_metadata(routes)
    if found:
        raise RuntimeError(
            "FastAPI drops the validation of these parameters, because their "
            "FastAPI marker is the default instead of part of the Annotated "
            "type; write `name: Annotated[T, Query(...)]` (or Header, Path, "
            "...) instead of `name: T = Query(...)`:\n"
            + "\n".join(f"- {entry}" for entry in found)
        )


__all__ = [
    "find_dropped_parameter_metadata",
    "require_parameter_metadata_kept",
]
