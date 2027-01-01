"""The setup script ``install.sh`` the kit renders for an app, run without
questions and without starting anything (``--yes --no-start``): what it
writes is what Compose and the app will read.

The script is rendered for the example app in ``installer_app/`` and run from
a copy of that app's files, the way a self-hoster runs it from the app's
checkout or tag. It needs only ``sh``; the ``docker compose config`` checks
run where Docker is installed.
"""

from __future__ import annotations

import json
import os
import pty
import re
import select
import shutil
import stat
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from inator_backend_kit import browser_session_config_from_env
from inator_backend_kit.installer import load_config, render

APP = Path(__file__).resolve().parent / "installer_app"
APP_FILES = ("docker-compose.yml", "docker-compose.postgres.yml", ".env.example")
PREFIX = "EXAMPLE"
DEFAULT_PORT = "9500"

# What an app's docs say an install must set.
REQUIRED = (
    "APP_IMAGE",
    "DATABASE_URL",
    "JWT_SECRET",
    "BOOTSTRAP_CODE",
    "BROWSER_SESSION_PUBLIC_ORIGIN",
)
SECRETS = ("JWT_SECRET", "BOOTSTRAP_CODE", "POSTGRES_PASSWORD")


@pytest.fixture(scope="module")
def script(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The rendered script beside the app's files, as in its repository."""
    repo = tmp_path_factory.mktemp("repo")
    for name in APP_FILES:
        shutil.copy(APP / name, repo / name)
    path = repo / "install.sh"
    path.write_text(render(load_config(APP / "install.toml")))
    return path


def _clean_env(**extra: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(f"{PREFIX}_") and not key.startswith("COMPOSE_")
    }
    env.update(extra)
    return env


def _run(
    script: Path,
    target: Path,
    *args: str,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["sh", str(script), "--yes", "--no-start", "--dir", str(target), *args],
        env=env or _clean_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        # No controlling terminal, as in CI: nothing may be asked.
        start_new_session=True,
        check=False,
    )
    if check:
        assert result.returncode == 0, result.stderr
    return result


def _env(target: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (target / ".env").read_text().splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key] = value
    return values


def _compose_config(target: Path) -> dict | None:
    if shutil.which("docker") is None:
        return None
    probe = subprocess.run(
        ["docker", "compose", "version"], capture_output=True, check=False
    )
    if probe.returncode != 0:
        return None
    result = subprocess.run(
        ["docker", "compose", "config", "--format", "json"],
        cwd=target,
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _value(config_value: str) -> str:
    """A value as the container gets it: `compose config` prints each $ as $$."""
    return config_value.replace("$$", "$")


def test_shellcheck_accepts_the_rendered_script(script: Path) -> None:
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("shellcheck is not installed (the test extra brings shellcheck-py)")
    assert subprocess.run(["sh", "-n", str(script)], check=False).returncode == 0
    result = subprocess.run(
        [shellcheck, "-s", "sh", "-S", "style", str(script)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout


def test_bundled_database_install(script: Path, tmp_path: Path) -> None:
    target = tmp_path / "app"
    result = _run(script, target, "--url", "https://example.example.org/")

    env_file = target / ".env"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    env = _env(target)
    for key in REQUIRED:
        assert env.get(key), key
    # Nothing .env.example leaves blank for the operator stays blank.
    assert [key for key, value in env.items() if not value] == []
    assert env["BROWSER_SESSION_PUBLIC_ORIGIN"] == "https://example.example.org"
    assert env["APP_BIND_ADDRESS"] == "127.0.0.1"
    assert "BROWSER_SESSION_ALLOW_INSECURE" not in env
    assert len(bytes.fromhex(env["JWT_SECRET"])) >= 32
    assert len(env["BOOTSTRAP_CODE"]) >= 16
    assert env["APP_IMAGE"] == "ghcr.io/inator3000/exampleinator3000:1.2.3"

    # The app reaches the PostgreSQL Compose starts beside it, with its password.
    compose_files = env["COMPOSE_FILE"].split(":")
    assert all((target / name).is_file() for name in compose_files)
    db_file = next(name for name in compose_files if name != "docker-compose.yml")
    db_compose = (target / db_file).read_text()
    url = urlsplit(env["DATABASE_URL"])
    assert url.scheme == "postgresql+asyncpg"
    assert url.hostname == "db"
    assert url.password == env["POSTGRES_PASSWORD"]
    assert re.search(rf"POSTGRES_USER: {re.escape(url.username)}\n", db_compose)
    assert re.search(rf"POSTGRES_DB: {re.escape(url.path[1:])}\n", db_compose)

    # The compose file is the app's own.
    assert (target / "docker-compose.yml").read_bytes() == (
        APP / "docker-compose.yml"
    ).read_bytes()

    output = result.stdout + result.stderr
    # The backup advice names every part a restore needs, the keys' volume and .env too.
    advice = next(line for line in result.stdout.splitlines() if "Back up" in line)
    for part in ("the database", env["EXAMPLE_FILES_HOST_DIR"], "data-encryption-keys volume", ".env"):
        assert part in advice, part
    assert (
        "Optional features (single sign-on, ntfy, Web Push) and every other setting:"
        " https://example.inator3000.app/install/configuration" in result.stdout
    )
    for key in SECRETS:
        assert env[key] not in output, key

    config = _compose_config(target)
    if config is not None:
        assert "db" in config["services"]
        app = config["services"]["app"]
        assert "db" in app["depends_on"]
        assert _value(app["environment"]["DATABASE_URL"]) == env["DATABASE_URL"]
        db_environment = config["services"]["db"]["environment"]
        assert _value(db_environment["POSTGRES_PASSWORD"]) == env["POSTGRES_PASSWORD"]
        assert app["ports"][0]["host_ip"] == "127.0.0.1"
        assert app["ports"][0]["published"] == DEFAULT_PORT


def test_external_database_install(script: Path, tmp_path: Path) -> None:
    target = tmp_path / "app"
    _run(
        script,
        target,
        "--url",
        "https://example.example.org",
        "--database",
        "external",
        env=_clean_env(EXAMPLE_DATABASE_URL="postgresql://ex:pa$$word@pg.lan:5432/ex"),
    )

    env = _env(target)
    assert env["DATABASE_URL"] == "postgresql+asyncpg://ex:pa$$word@pg.lan:5432/ex"
    assert "COMPOSE_FILE" not in env
    assert "POSTGRES_PASSWORD" not in env
    assert not (target / "docker-compose.postgres.yml").exists()

    config = _compose_config(target)
    if config is not None:
        assert set(config["services"]) == {"app"}
        app_environment = config["services"]["app"]["environment"]
        assert _value(app_environment["DATABASE_URL"]) == env["DATABASE_URL"]


def test_every_install_has_its_own_secrets(script: Path, tmp_path: Path) -> None:
    _run(script, tmp_path / "one", "--url", "https://example.example.org")
    _run(script, tmp_path / "two", "--url", "https://example.example.org")

    one, two = _env(tmp_path / "one"), _env(tmp_path / "two")
    for key in SECRETS:
        assert one[key] != two[key], key


def test_a_rerun_keeps_the_secrets_and_changes_only_what_it_is_given(
    script: Path, tmp_path: Path
) -> None:
    target = tmp_path / "app"
    _run(script, target, "--url", "https://example.example.org")
    before = _env(target)

    _run(script, target, "--port", "9200")

    after = _env(target)
    assert after["APP_PORT"] == "9200"
    assert {key: value for key, value in after.items() if key != "APP_PORT"} == {
        key: value for key, value in before.items() if key != "APP_PORT"
    }
    assert stat.S_IMODE((target / ".env").stat().st_mode) == 0o600


def test_a_rerun_refuses_to_change_the_bundled_database(
    script: Path, tmp_path: Path
) -> None:
    target = tmp_path / "app"
    _run(script, target, "--url", "https://example.example.org")
    before = (target / ".env").read_text()

    switched = _run(script, target, "--database", "external", check=False)
    new_password = _run(
        script,
        target,
        check=False,
        env=_clean_env(
            EXAMPLE_DATABASE_URL="postgresql://exampleinator:x@db/exampleinator"
        ),
    )

    assert switched.returncode != 0
    assert new_password.returncode != 0
    assert (target / ".env").read_text() == before


def test_a_lan_address_without_https(script: Path, tmp_path: Path) -> None:
    target = tmp_path / "app"
    _run(script, target, "--url", "http://192.168.1.20:9300")

    env = _env(target)
    assert env["BROWSER_SESSION_PUBLIC_ORIGIN"] == "http://192.168.1.20:9300"
    assert env["BROWSER_SESSION_ALLOW_INSECURE"] == "1"
    assert env["APP_BIND_ADDRESS"] == "0.0.0.0"
    assert env["APP_PORT"] == "9300"

    # The published port follows the address it served.
    _run(script, target, "--url", "http://192.168.1.20:9400")

    assert _env(target)["APP_PORT"] == "9400"

    _run(script, target, "--url", "https://example.example.org")

    env = _env(target)
    assert "BROWSER_SESSION_ALLOW_INSECURE" not in env
    assert env["APP_PORT"] == "9400"


def test_a_home_routers_lan_name_is_accepted_as_the_app_does(
    script: Path, tmp_path: Path
) -> None:
    target = tmp_path / "app"
    address = "http://example.lan:9300"
    _run(script, target, "--url", address, "--other-urls", "http://nas.lan:9300")

    env = _env(target)
    assert env["BROWSER_SESSION_PUBLIC_ORIGIN"] == address
    # The app's own check, with what the script wrote.
    config = browser_session_config_from_env(environ=env, session_model=object)
    assert config.public_origin == address
    assert "http://nas.lan:9300" in config.allowed_origins


def test_other_addresses_are_written_for_the_app_and_can_be_cleared(
    script: Path, tmp_path: Path
) -> None:
    target = tmp_path / "app"
    _run(
        script,
        target,
        "--url",
        "http://192.168.31.101:9500",
        "--other-urls",
        " http://10.12.255.5:9500/ ,, http://example.local:9500, http://[::1]:9500",
    )

    expected = "http://10.12.255.5:9500,http://example.local:9500,http://[::1]:9500"
    env = _env(target)
    assert env["BROWSER_SESSION_PUBLIC_ORIGIN"] == "http://192.168.31.101:9500"
    assert env["BROWSER_SESSION_ALLOWED_ORIGINS"] == expected
    assert env["BROWSER_SESSION_ALLOW_INSECURE"] == "1"
    config = _compose_config(target)
    if config is not None:
        app_environment = config["services"]["app"]["environment"]
        assert app_environment["BROWSER_SESSION_ALLOWED_ORIGINS"] == expected

    # A re-run keeps them unless told otherwise; - clears them.
    _run(script, target, "--port", "9200")
    assert _env(target)["BROWSER_SESSION_ALLOWED_ORIGINS"] == expected
    _run(script, target, "--other-urls", "-")
    assert "BROWSER_SESSION_ALLOWED_ORIGINS" not in _env(target)


def test_without_other_addresses_nothing_is_written(
    script: Path, tmp_path: Path
) -> None:
    target = tmp_path / "app"
    _run(script, target, "--url", "https://example.example.org")

    assert "BROWSER_SESSION_ALLOWED_ORIGINS" not in _env(target)


@pytest.mark.parametrize(
    ("url", "others"),
    [
        # An https address's cookies are never sent to a plain-HTTP one.
        ("https://example.example.org", "http://192.168.1.20:9500"),
        ("http://192.168.1.20:9500", "http://10.0.0.5:9500/app"),
        ("http://192.168.1.20:9500", "example.local"),
        # The app refuses a public plain-HTTP origin at start, and takes
        # 127.1 or 10.0.0.256 for a public name.
        ("http://192.168.1.20:9500", "http://example.example.org:9500"),
        ("http://192.168.1.20:9500", "http://1.1.1.1:9500"),
        ("http://192.168.1.20:9500", "http://2130706433:9500"),
        ("http://192.168.1.20:9500", "http://127.1:9500"),
        ("http://192.168.1.20:9500", "http://10.0.0.256:9500"),
        ("http://192.168.1.20:9500", "http://10.0.0.1.5:9500"),
        ("http://192.168.1.20:9500", "http://10.0.0.05:9500"),
        # IPv6: only loopback is offered.
        ("http://192.168.1.20:9500", "http://[fd00::1]:9500"),
        ("http://192.168.1.20:9500", "http://[fd00:::1]:9500"),
    ],
)
def test_other_addresses_that_cannot_work_are_refused(
    script: Path, tmp_path: Path, url: str, others: str
) -> None:
    target = tmp_path / "app"
    result = _run(script, target, "--url", url, "--other-urls", others, check=False)

    assert result.returncode != 0
    assert "address" in result.stderr
    assert not (target / ".env").exists()


def test_switching_to_https_refuses_kept_http_other_addresses(
    script: Path, tmp_path: Path
) -> None:
    target = tmp_path / "app"
    _run(
        script,
        target,
        "--url",
        "http://192.168.1.20:9500",
        "--other-urls",
        "http://10.0.0.5:9500",
    )
    before = (target / ".env").read_text()

    result = _run(script, target, "--url", "https://example.example.org", check=False)

    assert result.returncode != 0
    assert "--other-urls -" in result.stderr
    assert (target / ".env").read_text() == before


def _stub(directory: Path, name: str, output: str | None) -> None:
    stub = directory / name
    stub.write_text(
        "#!/bin/sh\n" + (f"printf '%s\\n' '{output}'\n" if output else "exit 1\n")
    )
    stub.chmod(0o755)


@pytest.mark.parametrize(
    ("route", "addresses", "default"),
    [
        # A server on a public address, with Docker's bridges beside it: the
        # app refuses a public plain-HTTP origin, so there is no default.
        (
            "1.1.1.1 via 203.0.113.1 dev eth0 src 203.0.113.5",
            "203.0.113.5 172.17.0.1",
            None,
        ),
        # A VPS with a provider network beside its public address: the route
        # out is public, so still no default.
        (
            "1.1.1.1 via 203.0.113.1 dev eth0 src 203.0.113.5",
            "203.0.113.5 10.0.0.7 172.17.0.1",
            None,
        ),
        (
            "1.1.1.1 via 192.168.1.1 dev eth0 src 192.168.1.20",
            "192.168.1.20 172.17.0.1",
            "192.168.1.20",
        ),
        # Without ip: hostname -I, Docker's 172.16.0.0/12 pools left out.
        (None, "172.17.0.1 10.0.0.7", "10.0.0.7"),
    ],
)
def test_the_default_address_is_a_private_one(
    script: Path, tmp_path: Path, route: str | None, addresses: str, default: str | None
) -> None:
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _stub(stubs, "ip", route)
    _stub(stubs, "hostname", addresses)
    env = _clean_env(PATH=f"{stubs}{os.pathsep}{os.environ['PATH']}")
    target = tmp_path / "app"

    result = _run(script, target, env=env, check=False)

    if default is None:
        assert result.returncode != 0
        assert "--url" in result.stderr
        assert not (target / ".env").exists()
    else:
        assert result.returncode == 0, result.stderr
        written = _env(target)
        assert (
            written["BROWSER_SESSION_PUBLIC_ORIGIN"]
            == f"http://{default}:{DEFAULT_PORT}"
        )
        assert written["APP_BIND_ADDRESS"] == "0.0.0.0"


def test_without_a_terminal_it_asks_nothing_and_stops(
    script: Path, tmp_path: Path
) -> None:
    result = subprocess.run(
        ["sh", str(script), "--no-start", "--dir", str(tmp_path / "app")],
        env=_clean_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        start_new_session=True,
        check=False,
    )

    assert result.returncode != 0
    assert "--yes" in result.stderr
    assert not (tmp_path / "app" / ".env").exists()


def test_secrets_on_the_command_line_are_refused(script: Path, tmp_path: Path) -> None:
    result = _run(script, tmp_path / "app", "--admin-password", "hunter22", check=False)

    assert result.returncode != 0
    assert "EXAMPLE_ADMIN_PASSWORD" in result.stderr
    assert "hunter22" not in result.stderr


# A docker that answers what install.sh asks while it starts the app. It
# records every command line; the account command's stdin goes to a file, and
# its answer (exit status, then the line it prints) comes from ACCOUNT_REPLY.
FAKE_DOCKER = r"""#!/bin/sh
printf '%s\n' "$*" >> "$DOCKER_LOG"
case "$*" in
"compose version --short") echo 2.40.3 ;;
"compose version" | info | "compose config --quiet" | "compose up -d") ;;
"compose ps -q app") echo f00d ;;
"version "*) echo "${DOCKER_ARCH:-amd64}" ;;
"volume inspect "*)
	[ "$3" = "${EXISTING_VOLUME:-}" ] || exit 1
	;;
inspect*) echo healthy ;;
"compose exec"*" list")
	[ -z "$ACCOUNTS" ] || printf '%s\n' "$ACCOUNTS"
	;;
"compose exec"*)
	cat > "$ACCOUNT_STDIN"
	status=${ACCOUNT_REPLY%%:*}
	echo "${ACCOUNT_REPLY#*:}"
	exit "$status"
	;;
*) ;;
esac
"""
ADMIN_PASSWORD = "unicorn tram 1999"


def _start_with_fake_docker(
    script: Path, tmp_path: Path, reply: str, accounts: str = ""
) -> tuple[subprocess.CompletedProcess[str], Path, str]:
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "docker").write_text(FAKE_DOCKER)
    (stubs / "docker").chmod(0o755)
    log, stdin = tmp_path / "docker.log", tmp_path / "account.stdin"
    env = _clean_env(
        PATH=f"{stubs}{os.pathsep}{os.environ['PATH']}",
        DOCKER_LOG=str(log),
        ACCOUNT_STDIN=str(stdin),
        ACCOUNT_REPLY=reply,
        ACCOUNTS=accounts,
        EXAMPLE_ADMIN_PASSWORD=ADMIN_PASSWORD,
    )
    target = tmp_path / "app"
    result = subprocess.run(
        [
            "sh",
            str(script),
            "--yes",
            "--dir",
            str(target),
            "--admin",
            "anna",
            "--url",
            "https://example.example.org",
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        start_new_session=True,
        check=False,
    )
    return result, target, log.read_text()


def test_the_first_account_s_password_goes_to_the_container_on_stdin_only(
    script: Path, tmp_path: Path
) -> None:
    result, target, command_lines = _start_with_fake_docker(
        script, tmp_path, "0:Created the account 'anna', an admin."
    )

    assert result.returncode == 0, result.stderr
    assert ADMIN_PASSWORD not in command_lines
    assert (tmp_path / "account.stdin").read_text() == f"{ADMIN_PASSWORD}\n"
    # The app's own interpreter and auth bundle, from install.toml.
    assert (
        "/app/backend/.venv/bin/python -m inator_backend_kit.accounts app.main:auth create"
        in command_lines
    )
    assert "Created the account 'anna', an admin." in result.stdout
    assert ADMIN_PASSWORD not in result.stdout + result.stderr
    # Once the account exists the setup code opens nothing: it leaves .env.
    assert "BOOTSTRAP_CODE" not in _env(target)


def test_a_refused_first_account_stops_and_keeps_the_setup_code(
    script: Path, tmp_path: Path
) -> None:
    result, target, _command_lines = _start_with_fake_docker(
        script,
        tmp_path,
        "5:accounts: The password must be at least 6 characters and at most 72 UTF-8 bytes",
    )

    assert result.returncode != 0
    assert "The password must be at least 6 characters" in result.stderr
    assert _env(target)["BOOTSTRAP_CODE"]


def test_an_install_with_accounts_gets_no_new_admin_and_loses_the_setup_code(
    script: Path, tmp_path: Path
) -> None:
    # The code is still in .env, but someone registered on the web page.
    result, target, command_lines = _start_with_fake_docker(
        script,
        tmp_path,
        "0:Created the account 'anna', an admin.",
        accounts="misaka\tadmin\t2026-12-08 22:00",
    )

    assert result.returncode == 0, result.stderr
    assert " create " not in command_lines
    assert not (tmp_path / "account.stdin").exists()
    assert "already has accounts" in result.stdout
    assert "BOOTSTRAP_CODE" not in _env(target)


def _run_with_docker(
    script: Path, target: Path, *args: str, **environ: str
) -> tuple[subprocess.CompletedProcess[str], str]:
    """A run with the stand-in docker; also the command lines it was given."""
    stubs = target.parent / "bin"
    stubs.mkdir(exist_ok=True)
    (stubs / "docker").write_text(FAKE_DOCKER)
    (stubs / "docker").chmod(0o755)
    log = target.parent / "docker.log"
    log.touch()
    path = environ.pop("PATH", os.environ["PATH"])
    env = _clean_env(
        PATH=f"{stubs}{os.pathsep}{path}",
        DOCKER_LOG=str(log),
        ACCOUNT_STDIN=str(target.parent / "account.stdin"),
        ACCOUNT_REPLY="0:ok",
        ACCOUNTS="",
        **environ,
    )
    return _run(script, target, *args, env=env, check=False), log.read_text()


@pytest.mark.parametrize(
    "url",
    [
        # The app refuses to start with these.
        "http://example.example.org",
        "http://203.0.113.5:9500",
        "https://example.example.org:99999",
        "https://example.example.org:0",
        "https://example.example.org:port",
        "https://user@example.example.org",
        "http://192.168.1.20:70000",
    ],
)
def test_an_address_the_app_refuses_is_refused_here(
    script: Path, tmp_path: Path, url: str
) -> None:
    fresh = _run(script, tmp_path / "fresh", "--url", url, check=False)

    assert fresh.returncode != 0
    assert "address" in fresh.stderr
    assert not (tmp_path / "fresh" / ".env").exists()

    # A re-run too, and it changes nothing.
    target = tmp_path / "app"
    _run(script, target, "--url", "https://example.example.org")
    before = (target / ".env").read_text()
    again = _run(script, target, "--url", url, check=False)

    assert again.returncode != 0
    assert (target / ".env").read_text() == before


def test_a_home_relative_directory_is_in_the_home_directory(
    script: Path, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    for number, (typed, expected) in enumerate(
        [("~/photos", f"{home}/photos"), ("photos", "./photos")]
    ):
        target = tmp_path / f"app{number}"
        _run(
            script,
            target,
            "--url",
            "https://example.example.org",
            "--files",
            typed,
            env=_clean_env(HOME=str(home)),
        )
        assert _env(target)["EXAMPLE_FILES_HOST_DIR"] == expected

    # Another account's home is not looked up; a directory called ~x is not made.
    refused = _run(
        script,
        tmp_path / "other",
        "--url",
        "https://example.example.org",
        "--files",
        "~rei/photos",
        check=False,
    )
    assert refused.returncode != 0
    assert "directory" in refused.stderr


# Prints what docker compose would read from the environment instead of .env.
ENVIRONMENT_DOCKER = r"""#!/bin/sh
case "$*" in
"compose version --short") echo 2.40.3 ;;
"compose config --quiet") env | sort > "$SEEN_ENVIRONMENT" ;;
"volume inspect "*) exit 1 ;;
esac
"""


def test_exported_variables_do_not_beat_what_is_written(
    script: Path, tmp_path: Path
) -> None:
    stubs, seen = tmp_path / "bin", tmp_path / "seen"
    stubs.mkdir()
    (stubs / "docker").write_text(ENVIRONMENT_DOCKER)
    (stubs / "docker").chmod(0o755)
    exported = {
        # The documented way to give the directory; Compose would read
        # "photos" as a named volume.
        "EXAMPLE_FILES_HOST_DIR": "photos",
        "APP_PORT": "1234",
        "POSTGRES_PASSWORD": "not-this-one",
        "COMPOSE_FILE": "elsewhere.yml",
        "COMPOSE_PROJECT_NAME": "elsewhere",
    }
    env = _clean_env(
        PATH=f"{stubs}{os.pathsep}{os.environ['PATH']}",
        SEEN_ENVIRONMENT=str(seen),
        UNRELATED="kept",
        **exported,
    )
    target = tmp_path / "app"

    result = _run(script, target, "--url", "https://example.example.org", env=env)

    assert result.returncode == 0, result.stderr
    names = {line.split("=", 1)[0] for line in seen.read_text().splitlines()}
    assert not names & set(exported)
    assert {"UNRELATED", "HOME", "PATH"} <= names
    written = _env(target)
    assert written["EXAMPLE_FILES_HOST_DIR"] == "./photos"
    assert written["APP_PORT"] == DEFAULT_PORT
    # A later plain `docker compose up -d` in the same shell would read them:
    # the names are said, a value never.
    for name in exported.keys() - {"COMPOSE_PROJECT_NAME"}:
        assert name in result.stderr
    # The project's name decides whose containers and volumes these are: .env
    # keeps it, so later commands mean the same ones.
    assert written["COMPOSE_PROJECT_NAME"] == "elsewhere"
    assert "not-this-one" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("url", "hint"),
    [
        ("mysql://u:p@h/db", "postgresql://"),
        ("postgresql://u:p w@h/db", "spaces"),
        # A raw @ in the password: the host would be read as ss@h.
        ("postgresql://u:p@ss@h/db", "%40"),
        ("postgresql://u:p@s/s@h/db", "%40"),
        ("postgresql://u:pss@h:port/db", "port"),
    ],
)
def test_a_database_url_that_cannot_work_is_refused(
    script: Path, tmp_path: Path, url: str, hint: str
) -> None:
    target = tmp_path / "app"
    result = _run(
        script,
        target,
        "--url",
        "https://example.example.org",
        "--database",
        "external",
        env=_clean_env(EXAMPLE_DATABASE_URL=url),
        check=False,
    )

    assert result.returncode != 0
    assert hint in result.stderr
    assert "ss@h" not in result.stderr
    assert not (target / ".env").exists()


def test_a_database_url_alone_means_an_external_database(
    script: Path, tmp_path: Path
) -> None:
    url = "postgresql://ex:pw@pg.lan:5432/ex?sslmode=verify-full&sslrootcert=/ca@home.crt"
    env = _clean_env(EXAMPLE_DATABASE_URL=url)
    target = tmp_path / "app"
    _run(script, target, "--url", "https://example.example.org", env=env)

    written = _env(target)
    assert written["DATABASE_URL"] == url.replace("postgresql", "postgresql+asyncpg", 1)
    assert "COMPOSE_FILE" not in written

    # Both at once contradict each other: neither is dropped silently.
    both = _run(
        script,
        tmp_path / "both",
        "--url",
        "https://example.example.org",
        "--database",
        "bundled",
        env=env,
        check=False,
    )
    assert both.returncode != 0
    assert "EXAMPLE_DATABASE_URL" in both.stderr


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p%40ss@h/db?password=hunter22",
        "postgresql://u:hunter22@h/db?sslmode=require&sslpassword=hunter22",
    ],
)
def test_no_part_of_the_database_password_is_shown(
    script: Path, tmp_path: Path, url: str
) -> None:
    target = tmp_path / "app"
    _run(
        script,
        target,
        "--url",
        "https://example.example.org",
        env=_clean_env(EXAMPLE_DATABASE_URL=url),
    )

    # The settings are shown on a re-run.
    shown = _run(script, target)

    assert "@h/db" in shown.stdout
    assert "hunter22" not in shown.stdout + shown.stderr
    assert "p%40ss" not in shown.stdout + shown.stderr


def test_a_machine_the_image_is_not_built_for_is_told_so(
    script: Path, tmp_path: Path
) -> None:
    address = ("--url", "https://example.example.org")
    target = tmp_path / "app"
    refused, _commands = _run_with_docker(script, target, *address, DOCKER_ARCH="arm64")

    # --no-start only writes the files, perhaps for another machine: a warning.
    assert refused.returncode == 0
    assert "arm64" in refused.stderr
    assert "amd64" in refused.stderr

    started = subprocess.run(
        ["sh", str(script), "--yes", "--dir", str(tmp_path / "start"), *address],
        env=_clean_env(
            PATH=f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
            DOCKER_LOG=str(tmp_path / "docker.log"),
            DOCKER_ARCH="arm64",
        ),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        start_new_session=True,
        check=False,
    )
    assert started.returncode != 0
    assert "arm64" in started.stderr
    assert not (tmp_path / "start" / ".env").exists()
    assert "compose up" not in (tmp_path / "docker.log").read_text()

    # An image of one's own may be built for it.
    own, _commands = _run_with_docker(
        script, tmp_path / "own", *address, "--image", "example:local", DOCKER_ARCH="arm64"
    )
    assert own.returncode == 0
    assert "arm64" not in own.stderr


def test_the_database_of_an_earlier_install_stops_a_first_one(
    script: Path, tmp_path: Path
) -> None:
    # Compose names the volume after the directory, in lower case and
    # without the characters it does not take.
    target = tmp_path / "My.App_1"
    address = ("--url", "https://example.example.org")

    result, commands = _run_with_docker(
        script, target, *address, EXISTING_VOLUME="myapp_1_pgdata"
    )

    assert result.returncode != 0
    assert "myapp_1_pgdata" in result.stderr
    assert not (target / ".env").exists()
    assert "volume rm" not in commands

    # An external database leaves the volume out of it, and so does a re-run.
    external, _commands = _run_with_docker(
        script,
        target,
        *address,
        EXISTING_VOLUME="myapp_1_pgdata",
        EXAMPLE_DATABASE_URL="postgresql://ex:pw@pg.lan/ex",
    )
    assert external.returncode == 0, external.stderr
    installed = tmp_path / "installed"
    _run_with_docker(script, installed, *address)
    again, _commands = _run_with_docker(
        script, installed, EXISTING_VOLUME="installed_pgdata"
    )
    assert again.returncode == 0, again.stderr


def test_a_rerun_to_a_lan_address_publishes_the_port_it_names(
    script: Path, tmp_path: Path
) -> None:
    target = tmp_path / "app"
    _run(script, target, "--url", "https://example.example.org")

    _run(script, target, "--url", "http://192.168.1.5:9100")

    env = _env(target)
    assert env["APP_PORT"] == "9100"
    assert env["APP_BIND_ADDRESS"] == "0.0.0.0"


BEHIND_A_PROXY = "127.0.0.1,172.16.0.0/12"
HTTPS = ("--url", "https://example.example.org")
LAN = ("--url", "http://172.20.1.5:9500")


@pytest.mark.parametrize(
    ("args", "trusted"),
    [
        (LAN, "127.0.0.1"),
        ((*LAN, "--bind", "172.20.1.5"), "127.0.0.1"),
        (("--url", "http://localhost:9500", "--bind", "0.0.0.0"), "127.0.0.1"),
        # A proxy on this machine, seen from Docker's network.
        (HTTPS, BEHIND_A_PROXY),
        ((*HTTPS, "--bind", "0.0.0.0"), BEHIND_A_PROXY),
        ((*LAN, "--bind", "127.0.0.1"), BEHIND_A_PROXY),
        ((*LAN, "--bind", "::1"), BEHIND_A_PROXY),
        # Something forwards port 80 to the app's.
        (("--url", "http://172.20.1.5"), BEHIND_A_PROXY),
        ((*LAN, "--other-urls", "https://example.example.org"), BEHIND_A_PROXY),
    ],
)
def test_only_an_app_behind_a_proxy_trusts_dockers_networks(
    script: Path, tmp_path: Path, args: tuple[str, ...], trusted: str
) -> None:
    target = tmp_path / "app"
    _run(script, target, *args)

    assert _env(target)["FORWARDED_ALLOW_IPS"] == trusted
    config = _compose_config(target)
    if config is not None:
        environment = config["services"]["app"]["environment"]
        assert environment["FORWARDED_ALLOW_IPS"] == trusted


@pytest.mark.parametrize(
    ("args", "warned"),
    [
        (HTTPS, False),
        (LAN, False),
        ((*HTTPS, "--bind", "::1"), False),
        ((*HTTPS, "--bind", "0.0.0.0"), True),
        (("--url", "http://172.20.1.5"), True),
        ((*LAN, "--other-urls", "https://example.example.org"), True),
    ],
)
def test_a_port_open_past_the_proxy_is_said(
    script: Path, tmp_path: Path, args: tuple[str, ...], warned: bool
) -> None:
    target = tmp_path / "app"
    first = _run(script, target, *args)
    again = _run(script, target)
    env_file = target / ".env"
    text = env_file.read_text()
    env_file.write_text(text.replace(f"FORWARDED_ALLOW_IPS={BEHIND_A_PROXY}\n", ""))
    unset = _run(script, target)
    env_file.write_text(text.replace(BEHIND_A_PROXY, "10.0.0.2"))
    named = _run(script, target)

    said = ["past the proxy" in run.stderr for run in (first, again, unset, named)]
    assert said == [warned, warned, warned, False]


def test_a_switch_to_a_proxy_without_a_default_in_compose(
    script: Path, tmp_path: Path
) -> None:
    """An app whose Compose file leaves it to .env: the line goes."""
    repo = tmp_path / "repo"
    shutil.copytree(script.parent, repo)
    compose = repo / "docker-compose.yml"
    compose.write_text(
        re.sub(r"(?m)^ *FORWARDED_ALLOW_IPS:.*\n", "", compose.read_text())
    )
    target = tmp_path / "app"
    # On the app's default port, so .env need not name it.
    _run(repo / "install.sh", target, *LAN)
    env_file = target / ".env"
    env_file.write_text(env_file.read_text().replace("APP_PORT=9500\n", ""))
    assert _env(target)["FORWARDED_ALLOW_IPS"] == "127.0.0.1"

    result = _run(repo / "install.sh", target, *HTTPS)

    assert "FORWARDED_ALLOW_IPS" not in _env(target)
    assert "FORWARDED_ALLOW_IPS" in result.stdout
    # The port stays open to others, but the app believes no address.
    assert _env(target)["APP_BIND_ADDRESS"] == "0.0.0.0"
    assert "past the proxy" not in result.stderr


def test_a_missing_listen_address_is_the_compose_files_loopback(
    script: Path, tmp_path: Path
) -> None:
    """Never reached from the LAN, so its 127.0.0.1 was someone's choice."""
    target = tmp_path / "app"
    _run(script, target, *LAN)
    env_file = target / ".env"
    text = env_file.read_text()
    env_file.write_text(text.replace("APP_BIND_ADDRESS=0.0.0.0\n", ""))

    _run(script, target, *HTTPS)

    assert _env(target)["FORWARDED_ALLOW_IPS"] == "127.0.0.1"


def test_a_rerun_between_a_proxy_and_a_lan_changes_whom_the_app_trusts(
    script: Path, tmp_path: Path
) -> None:
    target = tmp_path / "app"
    seen = []
    for args in (HTTPS, LAN, (), HTTPS, (), LAN):
        # Where the app listens is the proxy's side of the switch.
        bind = ("--bind", "127.0.0.1") if args == HTTPS else ()
        _run(script, target, *args, *bind)
        seen.append(_env(target)["FORWARDED_ALLOW_IPS"])

    direct = "127.0.0.1"
    assert seen == [
        BEHIND_A_PROXY,
        direct,
        direct,
        BEHIND_A_PROXY,
        BEHIND_A_PROXY,
        direct,
    ]


@pytest.mark.parametrize("left", [f"FORWARDED_ALLOW_IPS={BEHIND_A_PROXY}\n", ""])
def test_a_rerun_corrects_a_lan_install_of_an_earlier_script(
    script: Path, tmp_path: Path, left: str
) -> None:
    target = tmp_path / "app"
    _run(script, target, *LAN)
    env_file = target / ".env"
    text = env_file.read_text()
    env_file.write_text(text.replace("FORWARDED_ALLOW_IPS=127.0.0.1\n", left))
    assert _env(target).get("FORWARDED_ALLOW_IPS", "") != "127.0.0.1"

    result = _run(script, target)

    assert _env(target)["FORWARDED_ALLOW_IPS"] == "127.0.0.1"
    assert "FORWARDED_ALLOW_IPS=127.0.0.1" in result.stdout


@pytest.mark.parametrize(
    ("first", "chosen", "then"),
    [
        (LAN, "10.0.0.2", HTTPS),
        (HTTPS, "10.0.0.2", LAN),
        (HTTPS, "10.0.0.2", ()),
        # Narrowed to a proxy that shares the app's network.
        (HTTPS, "127.0.0.1", ()),
    ],
)
def test_a_rerun_keeps_a_proxy_someone_named(
    script: Path,
    tmp_path: Path,
    first: tuple[str, ...],
    chosen: str,
    then: tuple[str, ...],
) -> None:
    target = tmp_path / "app"
    _run(script, target, *first)
    env_file = target / ".env"
    env_file.write_text(
        re.sub(
            r"(?m)^FORWARDED_ALLOW_IPS=.*$",
            f"FORWARDED_ALLOW_IPS={chosen}",
            env_file.read_text(),
        )
    )

    _run(script, target, *then)

    assert _env(target)["FORWARDED_ALLOW_IPS"] == chosen


def test_a_rerun_keeps_a_port_and_an_address_it_is_given(
    script: Path, tmp_path: Path
) -> None:
    target = tmp_path / "app"
    _run(script, target, "--url", "https://example.example.org")

    result = _run(
        script,
        target,
        "--url",
        "http://192.168.1.5:9100",
        "--port",
        "9300",
        "--bind",
        "127.0.0.1",
    )

    env = _env(target)
    assert env["APP_PORT"] == "9300"
    assert env["APP_BIND_ADDRESS"] == "127.0.0.1"
    # Right behind a proxy only, so it is said.
    assert "9100" in result.stderr


def test_an_unedited_copy_of_the_example_is_a_first_install(
    script: Path, tmp_path: Path
) -> None:
    target = tmp_path / "app"
    target.mkdir()
    example = (APP / ".env.example").read_text()
    # Something set by hand before the script ran stays.
    (target / ".env").write_text(example + "NTFY_ALLOWED_NETWORKS=192.168.1.0/24\n")

    result = _run(script, target, "--url", "https://example.example.org")

    assert "already set up" not in result.stdout
    env = _env(target)
    for key in (*REQUIRED, "POSTGRES_PASSWORD", "COMPOSE_FILE"):
        assert env.get(key), key
    assert "example.internal" not in env["DATABASE_URL"]
    assert env["NTFY_ALLOWED_NETWORKS"] == "192.168.1.0/24"
    assert stat.S_IMODE((target / ".env").stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ("line", "named"),
    [
        ("BROWSER_SESSION_PUBLIC_ORIGIN=", "BROWSER_SESSION_PUBLIC_ORIGIN"),
        (
            "DATABASE_URL=postgresql+asyncpg://a:b@postgres.example.internal:5432/a",
            "DATABASE_URL",
        ),
    ],
)
def test_a_half_filled_env_is_not_called_set_up(
    script: Path, tmp_path: Path, line: str, named: str
) -> None:
    target = tmp_path / "app"
    _run(
        script,
        target,
        "--url",
        "https://example.example.org",
        env=_clean_env(EXAMPLE_DATABASE_URL="postgresql://ex:pw@pg.lan/ex"),
    )
    key = line.split("=", 1)[0]
    text = re.sub(rf"(?m)^{key}=.*$", line, (target / ".env").read_text())
    (target / ".env").write_text(text)

    result = _run(script, target, check=False)

    assert result.returncode != 0
    assert named in result.stderr
    assert "already set up" not in result.stdout
    assert (target / ".env").read_text() == text


@pytest.mark.parametrize("image", ["x'y z", "example:local latest", "$(id)", "-x"])
def test_an_image_that_is_no_image_is_refused(
    script: Path, tmp_path: Path, image: str
) -> None:
    target = tmp_path / "app"
    result = _run(
        script, target, "--url", "https://example.example.org", "--image", image, check=False
    )

    assert result.returncode != 0
    assert "image" in result.stderr
    assert not (target / ".env").exists()


def _answer(script: Path, target: Path, answers: list[tuple[str, str]], env: dict[str, str]) -> str:
    """Run it on a terminal, giving each answer when its question is asked."""
    pid, terminal = pty.fork()
    if pid == 0:
        os.execvpe("sh", ["sh", str(script), "--no-start", "--dir", str(target)], env)
    shown, asked = "", 0
    waiting = list(answers)
    deadline = time.monotonic() + 60
    try:
        while time.monotonic() < deadline:
            if waiting and waiting[0][0] in shown[asked:]:
                asked = len(shown)
                os.write(terminal, f"{waiting.pop(0)[1]}\n".encode())
            if select.select([terminal], [], [], 0.2)[0]:
                try:
                    block = os.read(terminal, 4096)
                except OSError:
                    break
                if not block:
                    break
                shown += block.decode()
    finally:
        os.close(terminal)
    _pid, status = os.waitpid(pid, 0)
    assert not waiting, f"never asked: {waiting}\n{shown}"
    assert os.waitstatus_to_exitcode(status) == 0, shown
    return shown


def test_on_a_terminal_a_wrong_answer_is_asked_again(script: Path, tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    target = tmp_path / "app"

    shown = _answer(
        script,
        target,
        [
            ("Address [", "http://example.example.org"),
            ("Address [", "http://192.168.1.5:9100/"),
            ("Other addresses (", ""),
            ("Listen address [0.0.0.0]", ""),
            ("Port [9100]", ""),
            ("Directory [", "."),
            ("Directory [", "~/photos"),
            ("Database (", "external"),
            ("Database URL: ", "postgresql://u:p@ss@h/db"),
            ("Database URL: ", "postgresql://u:p%40ss@h/db?sslmode=require"),
        ],
        env=_clean_env(HOME=str(home), EXAMPLE_URL="https://example.example.org"),
    )

    assert "%40" in shown
    env = _env(target)
    assert env["BROWSER_SESSION_PUBLIC_ORIGIN"] == "http://192.168.1.5:9100"
    assert env["APP_BIND_ADDRESS"] == "0.0.0.0"
    assert env["APP_PORT"] == "9100"
    assert env["EXAMPLE_FILES_HOST_DIR"] == f"{home}/photos"
    assert env["DATABASE_URL"] == "postgresql+asyncpg://u:p%40ss@h/db?sslmode=require"

    # And a re-run changes the address, with the port and the interface.
    _answer(
        script,
        target,
        [
            ("Change any of these?", "y"),
            ("Address [", "http://127.0.0.1:9200"),
            ("Other addresses (", ""),
            ("Listen address [", "127.0.0.1"),
            ("Port [9200]", ""),
            ("Directory [", ""),
            ("Database URL: ", ""),
        ],
        env=_clean_env(HOME=str(home)),
    )
    env = _env(target)
    assert env["APP_PORT"] == "9200"
    assert env["EXAMPLE_FILES_HOST_DIR"] == f"{home}/photos"
    assert env["DATABASE_URL"] == "postgresql+asyncpg://u:p%40ss@h/db?sslmode=require"


@pytest.mark.parametrize("choice", [".", "..", "/", "alias", "~/", "missing/..", "other-project"])
def test_uploads_require_a_dedicated_directory(
    script: Path, tmp_path: Path, choice: str
) -> None:
    target = tmp_path / "app"
    target.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (target / "alias").symlink_to(target)
    project = target / "other-project"
    project.mkdir()
    (project / "compose.yaml").touch()
    refused = _run(
        script, target, *HTTPS, "--files", choice, env=_clean_env(HOME=str(home)), check=False
    )
    assert refused.returncode != 0
    assert "dedicated" in refused.stderr
    assert not (target / ".env").exists()


@pytest.mark.parametrize(
    ("raw", "path"),
    [
        ("./archive # photos", "./archive"),
        ("'./family # album' # folder", "./family # album"),
        ('"./archive #2" # photos', "./archive #2"),
        ("./archive#2 # second", "./archive#2"),
    ],
)
def test_comments_do_not_become_part_of_the_upload_directory(
    script: Path, tmp_path: Path, raw: str, path: str
) -> None:
    _run(script, tmp_path, *HTTPS)
    env = tmp_path / ".env"
    key = "EXAMPLE_FILES_HOST_DIR"
    env.write_text(env.read_text().replace(f"{key}=./example-files", f"{key}={raw}"))
    _run(script, tmp_path)
    assert _env(tmp_path)[key] == path


@pytest.mark.parametrize("raw", [" './broken", "'./album' junk", "./album$USER"])
def test_an_ambiguous_upload_path_is_not_rewritten(
    script: Path, tmp_path: Path, raw: str
) -> None:
    _run(script, tmp_path, *HTTPS)
    env = tmp_path / ".env"
    before = env.read_text().replace("=./example-files", f"={raw}")
    env.write_text(before)
    assert _run(script, tmp_path, check=False).returncode != 0
    assert env.read_text() == before


def test_switching_upload_stores_needs_confirmation_even_with_yes(
    script: Path, tmp_path: Path
) -> None:
    _run(script, tmp_path, *HTTPS, "--files", "old")
    source = tmp_path / "old"
    source.mkdir()
    (source / "photo").touch()
    _run(script, tmp_path, "--files", "./old/")
    before = (tmp_path / ".env").read_bytes()
    refused = _run(script, tmp_path, "--files", "new", check=False)
    assert refused.returncode != 0
    assert (tmp_path / ".env").read_bytes() == before
    assert all(word in refused.stderr for word in ("./old", "./new", "--files-moved"))
    assert (source / "photo").exists()
    assert not (tmp_path / "new").exists()

    source.rename(tmp_path / "new")
    _run(script, tmp_path, "--files", "new", "--files-moved")
    assert _env(tmp_path)["EXAMPLE_FILES_HOST_DIR"] == "./new"


@pytest.mark.parametrize(
    "bind", ["999.999.999.999", "127.1", "1.2.3.04", "dead", ":::", "a::b::c", "1:2:3", ":1"]
)
def test_invalid_bind_addresses_are_not_written(
    script: Path, tmp_path: Path, bind: str
) -> None:
    refused = _run(script, tmp_path, *HTTPS, "--bind", bind, check=False)
    assert refused.returncode != 0
    assert not (tmp_path / ".env").exists()


@pytest.mark.parametrize("bind", ["::", "2001:db8::abcd", "1:2:3:4:5:6:7:8", "::ffff:192.0.2.1"])
def test_ipv6_bind_addresses_remain_available(
    script: Path, tmp_path: Path, bind: str
) -> None:
    _run(script, tmp_path, *HTTPS, "--bind", bind)
    assert _env(tmp_path)["APP_BIND_ADDRESS"] == bind


def test_ipv6_loopback_does_not_offer_an_unreachable_ipv4_install(
    script: Path, tmp_path: Path
) -> None:
    refused = _run(script, tmp_path, "--url", "http://[::1]:9081", check=False)
    assert refused.returncode != 0
    assert "127.0.0.1" in refused.stderr
    assert not (tmp_path / ".env").exists()

    _run(script, tmp_path, "--url", "http://[::1]:9081", "--bind", "::1")
    assert _env(tmp_path)["APP_BIND_ADDRESS"] == "::1"
    assert _env(tmp_path)["APP_PORT"] == "9081"


@pytest.mark.parametrize("entry", [".profile", "project/compose.yaml", "data"])
def test_a_first_install_cannot_claim_an_existing_tree(
    script: Path, tmp_path: Path, entry: str
) -> None:
    store = tmp_path / "existing"
    marker = store / entry
    marker.parent.mkdir(parents=True)
    marker.touch()
    target = tmp_path / "app"
    refused = _run(script, target, *HTTPS, "--files", str(store), check=False)
    assert refused.returncode != 0
    assert not (target / ".env").exists()
    assert "empty" in refused.stderr


def test_an_empty_store_can_be_used_and_then_filled(script: Path, tmp_path: Path) -> None:
    store = tmp_path / "uploads"
    store.mkdir()
    target = tmp_path / "app"
    _run(script, target, *HTTPS, "--files", str(store))
    (store / "photo").touch()
    _run(script, target)
    assert _env(target)["EXAMPLE_FILES_HOST_DIR"] == str(store)


def test_an_unreadable_store_is_not_mistaken_for_an_empty_one(
    script: Path, tmp_path: Path
) -> None:
    store = tmp_path / "existing"
    store.mkdir()
    (store / "photo").touch()
    target = tmp_path / "app"
    env = _clean_env()
    # Search is allowed so the path resolves; listing the contents is not.
    store.chmod(0o100)
    try:
        if os.access(store, os.R_OK):
            # A privileged test runner can read even an execute-only directory.
            _stub(tmp_path, "ls", None)
            env["PATH"] = f"{tmp_path}:{env['PATH']}"
        refused = _run(script, target, *HTTPS, "--files", str(store), env=env, check=False)
    finally:
        store.chmod(0o700)
    assert refused.returncode != 0
    assert not (target / ".env").exists()
    assert "empty" in refused.stderr
