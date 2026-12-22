"""The self-hoster's setup script, ``install.sh``, shared by the apps.

Every app with the kit's Compose layout ships the same POSIX ``sh`` script
(``install.sh.in`` next to this file): it asks a few questions, writes
``.env`` and the Compose files, starts the app and creates the first account
with :mod:`inator_backend_kit.accounts`. Only one block at its top names the
app. An app keeps those values in ``install.toml`` at its repository root and
commits the rendered script beside it, so people download one readable file
from the app's own tag::

    python -m inator_backend_kit.installer render install.toml > install.sh
    python -m inator_backend_kit.installer check install.toml

``check`` fails when ``install.sh`` is not exactly the template with the
app's values, or when the values do not match the app's Compose files (the
port, the file directory, the image, the bundled database's names). Run it in
the app's CI; a change to the script itself goes into the kit, and the apps
render again when they move to the new kit release. ``docs/installer.md``
describes the Compose layout the script expects.
"""

from __future__ import annotations

import difflib
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any

__all__ = [
    "InstallerConfig",
    "InstallerConfigError",
    "check",
    "load_config",
    "render",
    "template",
]

_URL = r"https://[a-z0-9]([a-z0-9.-]*[a-z0-9])?"


@dataclass(frozen=True)
class _Key:
    pattern: str
    meaning: str
    kind: type = str


# Each value is written into the script as it is: the patterns leave out
# quotes, $, backslashes, backquotes and newlines, so none can change what the
# script does beyond the value itself.
_KEYS: dict[str, _Key] = {
    "title": _Key(
        r"[A-Za-z0-9][A-Za-z0-9 .-]*", "the app's name, such as Familyinator 3000"
    ),
    "version": _Key(
        r"[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?",
        "the release the script belongs to, such as 1.0.0 (its tag is v<version>)",
    ),
    "image_repo": _Key(
        r"[a-z0-9]([a-z0-9._-]*[a-z0-9])?(/[a-z0-9]([a-z0-9._-]*[a-z0-9])?)+",
        "the image without a tag, such as ghcr.io/inator3000/familyinator3000",
    ),
    "raw_base": _Key(
        _URL + r"(/[A-Za-z0-9._~-]+)+",
        "where the tags' files download from, without the tag or a trailing /",
    ),
    "docs": _Key(_URL, "the docs site, an https:// origin"),
    "config_page": _Key(
        r"[a-z0-9-]+(/[a-z0-9-]+)*",
        "the docs page of every setting, below docs, such as reference/configuration",
    ),
    "optional_features": _Key(
        r"[A-Za-z0-9][A-Za-z0-9 ,-]*",
        "the features the help says can be set in .env later, such as single sign-on, ntfy",
    ),
    "example_url": _Key(
        _URL, "an example address for the help, such as https://family.example.com"
    ),
    "default_port": _Key(
        r"", "docker-compose.yml's host port when APP_PORT is unset", int
    ),
    "db_name": _Key(
        r"[a-z_][a-z0-9_]*",
        "the bundled PostgreSQL's role and database (docker-compose.postgres.yml)",
    ),
    "files_key": _Key(
        r"[A-Z][A-Z0-9_]*", "the .env key of the uploads' host directory"
    ),
    "files_default": _Key(
        r"\.{0,2}/[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*",
        "that directory's default, such as ./family-files",
    ),
    "files_what": _Key(
        r"[a-z0-9][a-z0-9 ,-]*", "what is kept there, such as photos and scans"
    ),
    "keys_volume": _Key(
        r"[a-z0-9][a-z0-9_.-]*",
        "the named volume of the app's keys, such as data-secrets",
    ),
    "env_prefix": _Key(
        r"[A-Z][A-Z0-9]*", "the prefix of the script's own variables, such as FAMILY"
    ),
    "python": _Key(
        r"/[A-Za-z0-9._/-]+", "the interpreter that runs the app in its container"
    ),
    "auth_bundle": _Key(
        r"[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_]*",
        "the app's create_auth_bundle(...) result, as <module>:<attribute>",
    ),
}
# Optional: a pyproject.toml, relative to install.toml, whose [project]
# version ``version`` must equal, so a release cannot ship the last one's script.
_VERSION_FROM = "version_from"

_PLACEHOLDER = re.compile(r"@([a-z_]+)@")


class InstallerConfigError(ValueError):
    """``install.toml`` cannot make a script: the message names the key."""


@dataclass(frozen=True)
class InstallerConfig:
    values: Mapping[str, str]
    # Where install.toml is: the app's repository root.
    root: Path | None = None
    version_from: str | None = None


def template() -> str:
    """The script with ``@key@`` where each app value goes."""
    return files(__name__).joinpath("install.sh.in").read_text(encoding="utf-8")


def _config_from_mapping(data: Mapping[str, Any], root: Path | None) -> InstallerConfig:
    unknown = sorted(set(data) - set(_KEYS) - {_VERSION_FROM})
    if unknown:
        raise InstallerConfigError(f"unknown key(s): {', '.join(unknown)}")
    values: dict[str, str] = {}
    for name, key in _KEYS.items():
        if name not in data:
            raise InstallerConfigError(f"{name} is missing: {key.meaning}")
        value = data[name]
        if key.kind is int:
            if type(value) is not int or not 1 <= value <= 65535:
                raise InstallerConfigError(
                    f"{name} must be a port number (1-65535): {key.meaning}"
                )
            values[name] = str(value)
            continue
        if not isinstance(value, str) or not re.fullmatch(key.pattern, value):
            raise InstallerConfigError(
                f"{name} is not valid ({value!r}): {key.meaning}"
            )
        values[name] = value
    version_from = data.get(_VERSION_FROM)
    if version_from is not None and not isinstance(version_from, str):
        raise InstallerConfigError(
            f"{_VERSION_FROM} must be a path relative to install.toml"
        )
    return InstallerConfig(values=values, root=root, version_from=version_from)


def load_config(path: str | Path) -> InstallerConfig:
    """Read and check ``install.toml``."""
    path = Path(path)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise InstallerConfigError(f"{path} is not TOML: {error}") from None
    return _config_from_mapping(data, path.resolve().parent)


def render(config: InstallerConfig | Mapping[str, Any]) -> str:
    """The app's ``install.sh``: the template with its values."""
    if not isinstance(config, InstallerConfig):
        config = _config_from_mapping(config, None)
    text = template()
    names = set(_PLACEHOLDER.findall(text))
    missing = names - set(config.values)
    if missing:  # pragma: no cover - a template that names a key the kit lacks
        raise RuntimeError(f"the template names unknown values: {sorted(missing)}")
    return _PLACEHOLDER.sub(lambda match: config.values[match.group(1)], text)


_DOCS_PAGE = re.compile(r"\$APP_DOCS/([a-z0-9/-]+)")


def _compose_problems(config: InstallerConfig, render_text: str = "") -> list[str]:
    """What the app's files (Compose, docs, pyproject) would contradict in the script."""
    root = config.root
    if root is None:
        return []
    values = config.values
    problems: list[str] = []
    main = root / "docker-compose.yml"
    db = root / "docker-compose.postgres.yml"
    for path in (main, db, root / ".env.example"):
        if not path.is_file():
            problems.append(
                f"{path.name} is missing: the script downloads it from the tag"
            )
    if main.is_file():
        text = main.read_text(encoding="utf-8")
        expected = {
            "${APP_PORT:-%s}" % values["default_port"]: "the host port (default_port)",
            "${%s:-%s}" % (values["files_key"], values["files_default"]): (
                "the uploads' directory (files_key, files_default)"
            ),
            "${APP_IMAGE:-%s:" % values["image_repo"]: "the image (image_repo)",
            "${APP_BIND_ADDRESS:-": "the listen address",
        }
        for needle, what in expected.items():
            if needle not in text:
                problems.append(f"docker-compose.yml has no {needle}...: {what}")
        volume = values["keys_volume"]
        # The short syntax (quoted or not); see docs/installer.md.
        if not re.search(rf"^\s*- [\"']?{re.escape(volume)}:/", text, re.M):
            problems.append(
                f"docker-compose.yml mounts no volume {volume} (keys_volume)"
            )
    if db.is_file():
        text = db.read_text(encoding="utf-8")
        for variable in ("POSTGRES_USER", "POSTGRES_DB"):
            if not re.search(
                rf"^\s*{variable}: {re.escape(values['db_name'])}\s*$", text, re.M
            ):
                problems.append(
                    f"docker-compose.postgres.yml does not set {variable}: {values['db_name']} (db_name)"
                )
        if not re.search(r"^\s*POSTGRES_PASSWORD: \$\{POSTGRES_PASSWORD", text, re.M):
            problems.append(
                "docker-compose.postgres.yml does not take POSTGRES_PASSWORD from .env"
            )
        # A first install looks for this volume of an earlier one.
        if not re.search(r"^\s*- [\"']?pgdata:/", text, re.M):
            problems.append(
                "docker-compose.postgres.yml does not keep the database in a volume named pgdata"
            )
    docs_source = root / "docs"
    if docs_source.is_dir():
        # Every docs link the script prints, and the one in its header.
        text = render_text.replace("$APP_CONFIG_PAGE", values["config_page"]).replace(
            values["docs"] + "/", "$APP_DOCS/"
        )
        for page in sorted(set(_DOCS_PAGE.findall(text))):
            if not (docs_source / f"{page}.md").is_file():
                problems.append(
                    f"the script links $APP_DOCS/{page}, but docs/{page}.md does not exist"
                )
    if config.version_from is not None:
        pyproject = root / config.version_from
        try:
            version = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"][
                "version"
            ]
        except OSError, KeyError, tomllib.TOMLDecodeError:
            problems.append(
                f"{config.version_from} has no [project] version ({_VERSION_FROM})"
            )
        else:
            if version != values["version"]:
                problems.append(
                    f"version is {values['version']}, but {config.version_from} says {version}:"
                    " the script would install the previous release"
                )
    return problems


def check(config_path: str | Path, script_path: str | Path | None = None) -> list[str]:
    """Problems with an app's ``install.sh``; empty when it is up to date."""
    config = load_config(config_path)
    script = (
        Path(script_path)
        if script_path is not None
        else Path(config_path).parent / "install.sh"
    )
    expected = render(config)
    problems = _compose_problems(config, expected)
    try:
        actual = script.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [*problems, f"{script} is missing"]
    if actual != expected:
        diff = difflib.unified_diff(
            actual.splitlines(keepends=True),
            expected.splitlines(keepends=True),
            fromfile=str(script),
            tofile="rendered",
            n=1,
        )
        shown = "".join(list(diff)[:60])
        problems.append(
            f"{script} is not the kit's template with install.toml's values; render it"
            f" again: python -m inator_backend_kit.installer render {config_path} -o {script}\n{shown}"
        )
    return problems
