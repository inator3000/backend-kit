"""Runtime application version and the shared version endpoint."""

from __future__ import annotations

import os
import re
from pathlib import Path

from fastapi import APIRouter
from pydantic import Field

from .api_models import StrictResponseModel

DEFAULT_VERSION_FILE = Path("/app/VERSION")
LOCAL_VERSION = "0.0.0+local"
VERSION_ENV_VAR = "APP_VERSION"

_SEMVER_IDENTIFIER = r"(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER = re.compile(
    rf"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    rf"(?:-{_SEMVER_IDENTIFIER}(?:\.{_SEMVER_IDENTIFIER})*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)


def _validate_version(version: str, *, source: str) -> str:
    if _SEMVER.fullmatch(version) is None:
        raise ValueError(f"{source} must contain a valid SemVer version")
    return version


def get_app_version(
    version_file: str | Path = DEFAULT_VERSION_FILE,
    *,
    env_var: str = VERSION_ENV_VAR,
) -> str:
    """Resolve the immutable application version for the running process.

    Production images write the CI-resolved version to ``/app/VERSION``. An
    environment value is an explicit fallback for non-container runtimes, and
    a stable SemVer local marker keeps ordinary development startup frictionless.
    Git and package metadata are deliberately outside the runtime contract.
    """

    path = Path(version_file)
    try:
        file_version = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        pass
    else:
        return _validate_version(file_version, source=str(path))

    env_version = os.environ.get(env_var)
    if env_version is not None:
        return _validate_version(env_version, source=env_var)

    return LOCAL_VERSION


class VersionResponse(StrictResponseModel):
    """The version payload shared by every Inator application."""

    version: str = Field(description="The application's canonical SemVer string")


def make_version_router(
    prefix: str = "/version",
    *,
    version_file: str | Path = DEFAULT_VERSION_FILE,
) -> APIRouter:
    """Create a version endpoint exposing one canonical SemVer string."""

    app_version = get_app_version(version_file)
    router = APIRouter(prefix=prefix, tags=["meta"])

    @router.get("")
    async def version() -> VersionResponse:
        return VersionResponse(version=app_version)

    # Uptime monitors probe with HEAD, as on /health and /ready (the server
    # drops the body on the wire). HEAD stays out of the schema, where a
    # GET/HEAD pair would share one operationId.
    router.add_api_route("", version, methods=["HEAD"], include_in_schema=False)

    return router
