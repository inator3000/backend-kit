"""Deterministic, atomic FastAPI OpenAPI export helpers."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Callable, Mapping, Sequence

from .version import LOCAL_VERSION


OpenAPIFactory = Callable[[], Mapping[str, Any]]


def serialize_openapi(document: Mapping[str, Any]) -> str:
    """Render one OpenAPI document in the fleet's canonical tracked format.

    ``info.version`` is always the local marker. The served document carries
    the version the process resolved, and a release job sets ``APP_VERSION``
    while it runs the tests, so a tracked contract that kept it would go stale
    at every tag. The served ``/openapi.json`` is not changed.
    """

    info = document.get("info")
    if isinstance(info, Mapping):
        document = {**document, "info": {**info, "version": LOCAL_VERSION}}
    return json.dumps(
        document,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    ) + "\n"


def atomic_write_text(path: Path, content: str) -> None:
    """Durably replace ``path`` with UTF-8 text from the same filesystem."""

    target = path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        dir=target.parent,
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def export_openapi(factory: OpenAPIFactory, output: Path) -> None:
    """Serialize and atomically publish a lazily constructed OpenAPI document."""

    atomic_write_text(output, serialize_openapi(factory()))


def openapi_export_main(
    factory: OpenAPIFactory,
    *,
    default_output: Path | None = None,
    argv: Sequence[str] | None = None,
) -> int:
    """Run the standard ``--output``/``--check`` app exporter CLI."""

    parser = argparse.ArgumentParser(
        description="Export the canonical FastAPI OpenAPI document"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=default_output,
        required=default_output is None,
    )
    parser.add_argument("--check", action="store_true")
    arguments = parser.parse_args(argv)
    output = arguments.output.resolve()
    rendered = serialize_openapi(factory())
    if arguments.check:
        if not output.is_file() or output.read_text(encoding="utf-8") != rendered:
            parser.error(f"OpenAPI snapshot is stale: {output}")
        return 0
    atomic_write_text(output, rendered)
    return 0


__all__ = [
    "OpenAPIFactory",
    "atomic_write_text",
    "export_openapi",
    "openapi_export_main",
    "serialize_openapi",
]
