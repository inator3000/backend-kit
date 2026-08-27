"""Stable, secret-safe value helpers for FastAPI contract serialization."""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
from hashlib import sha256
import inspect
import json
import re


_ADDRESS_RE = re.compile(r" at 0x[0-9a-fA-F]+")


def _symbol_name(value: object | None) -> str | None:
    if value is None:
        return None
    module = getattr(value, "__module__", None)
    qualname = getattr(value, "__qualname__", None)
    if isinstance(module, str) and isinstance(qualname, str):
        return f"{module}.{qualname}"
    value_type = type(value)
    return f"{value_type.__module__}.{value_type.__qualname__}"


def _canonical_digest(value: object) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode()
    return sha256(payload).hexdigest()


def _stable_text(value: object) -> str:
    rendered = str(value)
    if _ADDRESS_RE.search(rendered):
        return _symbol_name(value) or type(value).__name__
    return rendered


def _instance_state_items(value: object) -> tuple[tuple[str, object], ...]:
    """Read ``__dict__`` and slots without evaluating arbitrary properties."""

    state: dict[str, object] = {}
    try:
        attributes = object.__getattribute__(value, "__dict__")
    except AttributeError, TypeError:
        attributes = None
    if isinstance(attributes, Mapping):
        state.update(
            (name, item) for name, item in attributes.items() if isinstance(name, str)
        )

    for cls in type(value).__mro__:
        slots = cls.__dict__.get("__slots__", ())
        if isinstance(slots, str):
            slots = (slots,)
        for name in slots:
            if not isinstance(name, str) or name in {"__dict__", "__weakref__"}:
                continue
            try:
                state[name] = object.__getattribute__(value, name)
            except AttributeError:
                continue

    return tuple(sorted(state.items()))


def _unwrap_partial(value: object) -> object:
    while isinstance(value, partial):
        value = value.func
    try:
        return inspect.unwrap(value)
    except TypeError, ValueError:
        return value


def _callable_kinds(value: object | None) -> tuple[bool, bool, bool]:
    if value is None:
        return False, False, False
    target = _unwrap_partial(value)
    if inspect.isclass(target):
        return False, False, False

    candidates = [target]
    call = getattr(type(target), "__call__", None)
    if call is not None:
        candidates.append(_unwrap_partial(call))
    return (
        any(inspect.isgeneratorfunction(candidate) for candidate in candidates),
        any(inspect.isasyncgenfunction(candidate) for candidate in candidates),
        any(inspect.iscoroutinefunction(candidate) for candidate in candidates),
    )
