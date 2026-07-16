"""App version probe — git tag + commit, with /app/VERSION fallback for Docker."""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from typing import Optional

from fastapi import APIRouter


@dataclass
class VersionInfo:
    version: str
    tag: str
    commit: str
    commits_since_tag: int
    full: str

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "tag": self.tag,
            "commit": self.commit,
            "commits_since_tag": self.commits_since_tag,
            "full": self.full,
        }


def _read_version_file() -> Optional[str]:
    for path in ["/app/VERSION", os.path.join(os.path.dirname(__file__), "..", "VERSION")]:
        try:
            with open(path) as f:
                return f.read().strip()
        except FileNotFoundError:
            continue
    return None


def get_git_info(app_version: str = "0.1.0") -> VersionInfo:
    """Return tag/commit info from `git` if available, else from the bundled
    VERSION file Docker writes during build. `app_version` is the static
    semver the caller wants to expose under `version`."""
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], stderr=subprocess.DEVNULL
        ).decode().strip()
    except Exception:
        commit = None

    try:
        tag = subprocess.check_output(
            ["git", "describe", "--tags", "--abbrev=0"], stderr=subprocess.DEVNULL
        ).decode().strip()
    except Exception:
        tag = None

    try:
        commits_since = int(subprocess.check_output(
            ["git", "rev-list", f"{tag}..HEAD", "--count"], stderr=subprocess.DEVNULL
        ).decode().strip()) if tag else 0
    except Exception:
        commits_since = 0

    if commit and tag:
        full = f"{tag}+{commits_since}.{commit}" if commits_since > 0 else f"{tag} ({commit})"
        return VersionInfo(app_version, tag, commit, commits_since, full)

    version_file = _read_version_file()
    if version_file:
        parts = version_file.split("-")
        if len(parts) >= 3:
            return VersionInfo(app_version, parts[0], parts[2].lstrip("g"), int(parts[1]), version_file)
        return VersionInfo(app_version, version_file, version_file, 0, version_file)

    return VersionInfo(app_version, f"v{app_version}", "unknown", 0, f"v{app_version}")


def make_version_router(app_version: str = "0.1.0", prefix: str = "/version") -> APIRouter:
    """Drop-in `/version` endpoint returning the VersionInfo dict."""
    router = APIRouter(prefix=prefix, tags=["meta"])

    @router.get("")
    async def version() -> dict:
        return get_git_info(app_version).to_dict()

    return router
