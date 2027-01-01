# The setup script (`install.sh`)

Every app with the kit's Compose layout offers self-hosters the same setup
script. It is POSIX `sh` that needs only Docker with Compose v2: it asks a
few questions (or takes options with `--yes`), writes `.env` (mode 600, with
generated secrets) and the Compose files, starts the app, waits for
`/api/ready` and creates the first account with the kit's
[account command](../README.md#first-account-instance-settings-and-the-admin-api)
(`inator_backend_kit.accounts`). Run again in the same directory, it shows
the settings, keeps every secret and changes only what it is told.

Use a dedicated directory for uploads. On first installation choose a new
or empty directory, including no hidden files. On reruns the existing store
can contain uploaded files. Starting the service hands ownership
of its contents to the app. Never mount a project, a home directory or the
root filesystem. The installer checks physical directories and accepts
`..` only as a leading path component. The ownership handoff also refuses
standard Compose filenames at the store root, including for manual setups.

Use a plain, single-line assignment for the upload directory in `.env`.
An inline comment after whitespace is not part of the path. Quote the
whole path if it contains a space followed by a literal `#`.

Changing the upload directory does **not** move any files. Stop the app,
back up the old directory and database, copy the contents to the new
location and verify the copy. Then confirm the change interactively or
pass `--files-moved` with `--files DIR`; `--yes` alone is not confirmation.

What it refuses or says before it changes anything:

- an address the app would not start with: a public `http://` one (local names
  are single-label ones, `.localhost`, `.local`, `.lan` and `.home.arpa`), a
  port out of range, a path; in a first install, in a re-run and in `--other-urls`;
- an invalid IPv4 or IPv6 listen address, or an HTTP loopback URL using
  `[::1]` with the default IPv4 listener (choose `127.0.0.1` or explicitly
  `--bind ::1` on an IPv6 setup);
- an external database URL that cannot work (another scheme, spaces, an
  unencoded `@` in the password, a bad port), with `--yes` too.
  `<PREFIX>_DATABASE_URL` implies `--database external` and contradicts
  `--database bundled`. `?sslmode=require` and stricter modes work;
- a volume `<project>_pgdata` on a first install with the bundled database:
  an earlier installation's, whose password a new `.env` would not have. The
  script never deletes it;
- a machine that is not amd64, when the image is the published one
  (`DOCKER_DEFAULT_PLATFORM=linux/amd64` says that emulation is set up; with
  `--no-start` it is a warning);
- a `.env` that is there but not filled in. An unedited copy of
  `.env.example` counts as a first install and is filled in.

Docker Compose takes an exported variable over the same one in `.env`. The
script ignores exported variables the Compose files read (and
`COMPOSE_FILE`, `COMPOSE_PROFILES`…) once `.env` is written, and names those
that differ. An exported `COMPOSE_PROJECT_NAME` is kept, in `.env`.

A re-run from an `https://` address to `http://<LAN address>:<port>` publishes
that port on all interfaces, unless `--port` or `--bind` say otherwise.

The script also sets whose `X-Forwarded-For` the app believes
(`FORWARDED_ALLOW_IPS`, kit 2.34.1+). Browsers reach the app directly when its
addresses are all `http://`, the main one names the published port and the app
does not listen on loopback only: then it is `127.0.0.1`, because the Compose
file's default has Docker's networks in it and a LAN can use the same range.
Otherwise the default stays: a proxy on the machine is seen from Docker's
network. A re-run that goes from one to the other changes it, and corrects a
LAN install an earlier script left at the default. Any other value is kept, and
so is `127.0.0.1` behind a proxy. The default written out by hand looks like no
choice at all: on a LAN install the script replaces it.

Behind a proxy with a listen address other machines can reach (`--bind
0.0.0.0`), the default is still kept, and a machine in Docker's range that goes
past the proxy is believed too. The script cannot know where the proxy is, so it
warns: listen on `127.0.0.1` when the proxy is on this machine, else set
`FORWARDED_ALLOW_IPS` to the proxy's address.

The script lives once, in the kit: `src/inator_backend_kit/installer/install.sh.in`.
Only its first block names the app. Each app keeps that block's values in
`install.toml` at its repository root and commits the rendered script as
`install.sh` beside it, so a self-hoster downloads one readable file from the
app's own tag, and nothing else is fetched to run it.

```bash
uv run --project backend python -m inator_backend_kit.installer render install.toml -o install.sh
uv run --project backend python -m inator_backend_kit.installer check install.toml
```

`check` exits 1 when:

- `install.sh` is not exactly the template with the app's values (it prints
  the difference and the `render` command);
- the values contradict the app's files: `docker-compose.yml` has no
  `${APP_PORT:-<default_port>}`, `${<files_key>:-<files_default>}`,
  `${APP_IMAGE:-<image_repo>:…}` or `${APP_BIND_ADDRESS:-…}`, or has no
  `- <keys_volume>:/…` volume entry (the short syntax, quoted or not; the
  check reads text, not YAML, so it does not tell which service has it);
  `docker-compose.postgres.yml` does not set `POSTGRES_USER` and
  `POSTGRES_DB` to `db_name`, does not take `POSTGRES_PASSWORD` from
  `.env` or does not keep the database in a volume named `pgdata`; one of the three files the script downloads is missing;
- `version_from` is set and that pyproject's `[project] version` is not
  `version` (a release would ship the previous release's script);
- the repository has a `docs/` directory and a page the script links
  (`<docs>/<page>`, `config_page` included) has no `docs/<page>.md`. The
  pages it links: `install/quick-start`, `install/requirements`,
  `install/docker-compose`, `install/reverse-proxy`,
  `install/backup-and-restore`, `administration/accounts` (with a
  `#from-the-command-line` heading, which the check does not read) and
  `config_page`.

It exits 2 when `install.toml` cannot be used. Run `check` in the app's CI
(a backend test that calls `inator_backend_kit.installer.check` works too).
A change to the script goes into the kit; the apps render it again when they
move to the kit release that has it.

## `install.toml`

```toml
title = "Familyinator 3000"
version = "1.0.0"                          # the release; files come from tag v1.0.0
version_from = "backend/pyproject.toml"    # optional: check that it says the same
image_repo = "ghcr.io/inator3000/familyinator3000"
raw_base = "https://raw.githubusercontent.com/inator3000/familyinator3000"
docs = "https://family.inator3000.app"
config_page = "reference/configuration"     # the docs page of every setting
example_url = "https://family.example.com" # shown in the help
default_port = 9100                        # docker-compose.yml's ${APP_PORT:-9100}
db_name = "familyinator"                   # docker-compose.postgres.yml's role and database
files_key = "FAMILY_FILES_HOST_DIR"        # the uploads' host directory...
files_default = "./family-files"           # ...its default...
files_what = "photos and scans"            # ...and what is kept there
keys_volume = "data-secrets"               # the named volume of the app's keys
optional_features = "single sign-on, ntfy, Web Push, the map"  # named in --help
env_prefix = "FAMILY"                      # FAMILY_URL, FAMILY_ADMIN_PASSWORD...
python = "/app/backend/.venv/bin/python"   # the app's interpreter in its image
auth_bundle = "app.main:auth"              # its create_auth_bundle(...) result
```

Every key except `version_from` is required, and unknown keys are refused.
Each value is written into the script as it is, so each is checked against
a narrow pattern: no quotes, `$`, backquotes, backslashes or newlines.

## The Compose layout the script expects

- `docker-compose.yml` at the repository root with an `app` service that
  reads `.env` (`env_file: .env`), runs `${APP_IMAGE:-<image_repo>:latest}`,
  publishes `${APP_BIND_ADDRESS:-127.0.0.1}:${APP_PORT:-<default_port>}:8000`,
  bind-mounts `${<files_key>:-<files_default>}`, mounts the `keys_volume`
  named volume as `- <keys_volume>:/…` (the script's last words name it for
  backups), and has a
  health check on `/api/ready` (the script waits for `healthy`).
- `docker-compose.postgres.yml`: a `db` service with `POSTGRES_USER` and
  `POSTGRES_DB` set to `db_name` and `POSTGRES_PASSWORD:
  ${POSTGRES_PASSWORD:?…}` and its data in the named volume `pgdata`, which
  `app` (and any migration service) depends on. The script sets `COMPOSE_FILE=docker-compose.yml:docker-compose.postgres.yml`
  and `DATABASE_URL=postgresql+asyncpg://<db_name>:<password>@db:5432/<db_name>`.
- `.env.example`: the script's starting `.env`. Its `DATABASE_URL` names a
  host below `example.internal`, by which the script knows it was not filled
  in, and `JWT_SECRET` and `BROWSER_SESSION_PUBLIC_ORIGIN` are empty. It fills `JWT_SECRET`,
  `BOOTSTRAP_CODE`, `DATABASE_URL`, `BROWSER_SESSION_PUBLIC_ORIGIN`,
  `BROWSER_SESSION_ALLOW_INSECURE` (for an `http://` address),
  `BROWSER_SESSION_ALLOWED_ORIGINS` (`--other-urls`, kit 2.31.0+),
  `APP_BIND_ADDRESS`, `APP_PORT`, `FORWARDED_ALLOW_IPS` (kit 2.34.1+; the
  default it goes back to is read from `docker-compose.yml`'s
  `${FORWARDED_ALLOW_IPS:-…}`), `<files_key>`, `APP_IMAGE` and, with the
  bundled database, `COMPOSE_FILE` and `POSTGRES_PASSWORD`. A commented-out
  `# KEY=` line is replaced in place; a missing one is added at the end.
- The image runs the app as `10001:10001` (the account command runs as that
  user: `docker compose exec -u 10001:10001 app`), has the app's interpreter
  at `python`, and `auth_bundle` loads there with the account command's
  operator (`AuthBundle.accounts`).

The script downloads these three files from `<raw_base>/v<version>/` unless
it runs from a checkout that has them, or `--source DIR|URL` says otherwise
(a release candidate, or a test before the tag exists).
