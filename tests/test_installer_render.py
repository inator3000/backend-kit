"""``inator_backend_kit.installer``: an app's ``install.sh`` from the kit's
template and the app's ``install.toml``, and the check that keeps the
committed copy from drifting.

A value reaches the script as written, so the config refuses anything that
could change what the script does; ``check`` fails on a script that is not
the current template, and on values the app's Compose files contradict.
"""

from __future__ import annotations

import shutil
import stat
import tomllib
from pathlib import Path

import pytest

from inator_backend_kit.installer import (
    InstallerConfigError,
    check,
    load_config,
    render,
)
from inator_backend_kit.installer.__main__ import main

APP = Path(__file__).resolve().parent / "installer_app"


@pytest.fixture
def app(tmp_path: Path) -> Path:
    """A copy of the example app with its rendered, committed script."""
    root = tmp_path / "app"
    shutil.copytree(APP, root)
    (root / "install.sh").write_text(render(load_config(root / "install.toml")))
    return root


def _values() -> dict:
    return tomllib.loads((APP / "install.toml").read_text())


def test_the_script_carries_the_app_s_values_and_no_placeholder() -> None:
    script = render(_values())

    assert script.startswith("#!/bin/sh\n# Exampleinator 3000: set up an installation")
    assert 'APP_TITLE="Exampleinator 3000"\n' in script
    assert "APP_VERSION=1.2.3\n" in script
    assert "APP_DEFAULT_PORT=9500\n" in script
    assert "OPT_PREFIX=EXAMPLE\n" in script
    assert "APP_KEYS_VOLUME=data-encryption-keys\n" in script
    assert "# Docs: https://example.inator3000.app/install/quick-start\n" in script
    assert "@" + "title@" not in script
    for line in script.splitlines():
        assert "@example_url@" not in line and "@docs@" not in line


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("title", 'Example" ; rm -rf ~ ; "'),
        ("title", "Example $(id)"),
        ("files_what", "photos`id`"),
        ("version", "1.0"),
        ("version", "1.0.0\nrm -rf ~"),
        ("image_repo", "ghcr.io/inator3000/example:1.0.0"),
        ("raw_base", "http://raw.githubusercontent.com/inator3000/example"),
        ("raw_base", "https://raw.githubusercontent.com/inator3000/example/"),
        ("docs", "https://example.inator3000.app/docs"),
        ("default_port", 70000),
        ("default_port", "9500"),
        ("db_name", "Example-DB"),
        ("files_key", "example_files"),
        ("files_default", "example files"),
        ("env_prefix", "EXAMPLE_"),
        ("python", "python3"),
        ("auth_bundle", "app.main"),
    ],
)
def test_a_value_that_could_change_the_script_is_refused(
    key: str, value: object
) -> None:
    values = _values() | {key: value}

    with pytest.raises(InstallerConfigError, match=key):
        render(values)


def test_a_missing_or_unknown_key_is_named() -> None:
    values = _values()
    del values["db_name"]
    with pytest.raises(InstallerConfigError, match="db_name is missing"):
        render(values)

    with pytest.raises(InstallerConfigError, match="unknown key.*db_nmae"):
        render(_values() | {"db_nmae": "x"})


def test_an_up_to_date_script_passes(app: Path) -> None:
    assert check(app / "install.toml") == []
    assert main(["check", str(app / "install.toml")]) == 0


def test_an_edited_script_fails_with_the_difference(
    app: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = app / "install.sh"
    script.write_text(
        script.read_text().replace("APP_DEFAULT_PORT=9500", "APP_DEFAULT_PORT=9501")
    )

    assert main(["check", str(app / "install.toml")]) == 1
    error = capsys.readouterr().err
    assert "render it" in error
    assert "-APP_DEFAULT_PORT=9501" in error
    assert "+APP_DEFAULT_PORT=9500" in error


def test_values_the_compose_files_contradict_fail(app: Path) -> None:
    config = app / "install.toml"
    config.write_text(
        config.read_text()
        .replace("default_port = 9500", "default_port = 9100")
        .replace('db_name = "exampleinator"', 'db_name = "example"')
        .replace('keys_volume = "data-encryption-keys"', 'keys_volume = "data-secrets"')
    )
    (app / "install.sh").write_text(render(load_config(config)))

    problems = "\n".join(check(config))

    assert "APP_PORT:-9100" in problems
    assert "POSTGRES_USER: example (db_name)" in problems
    assert "mounts no volume data-secrets (keys_volume)" in problems


def test_a_database_volume_the_script_would_not_find_fails(app: Path) -> None:
    compose = app / "docker-compose.postgres.yml"
    compose.write_text(compose.read_text().replace("pgdata", "database"))

    assert any("volume named pgdata" in problem for problem in check(app / "install.toml"))


def test_a_quoted_keys_volume_entry_is_accepted(app: Path) -> None:
    compose = app / "docker-compose.yml"
    compose.write_text(
        compose.read_text().replace(
            "- data-encryption-keys:/app/data-secrets",
            '- "data-encryption-keys:/app/data-secrets"',
        )
    )

    assert check(app / "install.toml") == []


def test_a_docs_page_the_script_links_must_exist(app: Path) -> None:
    (app / "docs" / "install" / "configuration.md").unlink()
    (app / "docs" / "install" / "quick-start.md").unlink()

    problems = "\n".join(check(app / "install.toml"))

    assert (
        "$APP_DOCS/install/configuration, but docs/install/configuration.md" in problems
    )
    assert "docs/install/quick-start.md does not exist" in problems


def test_the_help_names_the_app_s_settings_page_and_features() -> None:
    script = render(_values())

    assert "Optional features (single sign-on, ntfy, Web Push) can be set in" in script
    assert "APP_CONFIG_PAGE=install/configuration\n" in script
    assert "reference/configuration" not in script


def test_a_missing_app_file_fails(app: Path) -> None:
    (app / "docker-compose.postgres.yml").unlink()

    assert any(
        "docker-compose.postgres.yml is missing" in p
        for p in check(app / "install.toml")
    )


def test_a_release_cannot_ship_the_previous_version_s_script(app: Path) -> None:
    pyproject = app / "backend" / "pyproject.toml"
    pyproject.write_text(pyproject.read_text().replace("1.2.3", "1.3.0"))

    problems = check(app / "install.toml")

    assert any("previous release" in problem for problem in problems)


def test_render_writes_an_executable_script(app: Path, tmp_path: Path) -> None:
    output = tmp_path / "install.sh"

    assert main(["render", str(app / "install.toml"), "-o", str(output)]) == 0

    assert output.read_text() == (app / "install.sh").read_text()
    assert stat.S_IMODE(output.stat().st_mode) == 0o755


def test_an_unusable_config_exits_2(
    app: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = app / "install.toml"
    config.write_text(
        config.read_text().replace('env_prefix = "EXAMPLE"', 'env_prefix = "$X"')
    )

    assert main(["check", str(config)]) == 2
    assert "env_prefix" in capsys.readouterr().err
