# Deployment configuration

Inator3000 applications are open-source projects that anyone can install.
The operator's installation is one deployment among many. The code, tests, CI
and release workflows therefore cannot know which domain an instance serves or
where its database lives. Anything specific to an installation comes from that
installation's environment.

This document covers the configuration contract. Code boundaries are covered
in [application architecture](application-architecture.md).

## No deployment domain in code

An application does not contain the public address of any installation. That
includes its own production host (`https://<name>.example.org` and
similar):

- no hardcoded origin or base URL in `config.py`, settings defaults, FastAPI
  wiring or frontend code;
- no deployment domain as the default of `os.environ.get(...)`, of a
  `default_public_origin=` argument or of a compose `${VAR:-...}` fallback;
- no production URL in `.env.example`, README install commands, agent install
  scripts or example agent configuration. Use a placeholder such as
  `https://app.example` and say that the value is required;
- tests and fixtures use reserved names (`example.test`, `app.example`,
  `127.0.0.1`), never a real deployment.

The browser-session origin comes from `BROWSER_SESSION_PUBLIC_ORIGIN`. Call
`browser_session_config_from_env()` without `default_public_origin`; the loader
then refuses to start when the variable is missing:

```python
browser_session_config_from_env(
    session_model=BrowserSession,
    cookie_path="/api/auth",
)
```

This requires backend-kit 0.2.8 or newer; on 0.2.7 and older the
`default_public_origin` argument is mandatory.

Since 0.6.0 a missing, padded or malformed value fails with a message that
names the variable and gives a working example
(`BROWSER_SESSION_PUBLIC_ORIGIN is required: set it to the exact origin
browsers use to reach this install, scheme and host without a path, e.g.
https://app.example.com`). An application-local
`browser_session_public_origin()` helper that only re-checks the variable and
passes it back as `default_public_origin` adds nothing: delete it and call the
loader without the argument.

`BROWSER_SESSION_PUBLIC_ORIGIN` takes one address. Since 2.31.0 an install
reached at more than one (two LAN addresses, a LAN address and a tailnet name)
lists the others, comma-separated, in `BROWSER_SESSION_ALLOWED_ORIGINS`:

```dotenv
BROWSER_SESSION_PUBLIC_ORIGIN=http://192.168.31.101:9100
BROWSER_SESSION_ALLOWED_ORIGINS=http://10.12.255.5:9100,http://family.local:9100
BROWSER_SESSION_ALLOW_INSECURE=1
```

Each is checked like the public origin (HTTPS, or with
`BROWSER_SESSION_ALLOW_INSECURE=1` an exact local/LAN http origin), and they
join any `allowed_origins` the application passes in code. They only pass the
origin check: links, invites, single sign-on and notifications keep using the
public origin, and each address keeps its own sign-in, since a browser keeps
cookies per address. A comma in `BROWSER_SESSION_PUBLIC_ORIGIN` stops the
process with a message that names `BROWSER_SESSION_ALLOWED_ORIGINS`.

A request from any other origin gets a 403 whose detail is the code
`origin_not_allowed` with the browser's origin, the app's address
(`expected_origin`) and whether that address was configured or derived from
the request (`source`), and the server logs one warning per refused origin:

```text
refused browser origin 'http://127.0.0.1:9100'; the app's address is 'http://localhost:9100' (BROWSER_SESSION_PUBLIC_ORIGIN; list other addresses in BROWSER_SESSION_ALLOWED_ORIGINS)
```

An application that needs its public URL for another reason, such as generated
install metadata or signed links, reads a required variable (for example
`PUBLIC_BASE_URL`). It fails at startup when the value is missing or has
surrounding whitespace, and it does not repair or guess the value.

A missing value must stop the process with an error that names the variable.
Silently falling back to someone else's domain is worse than not starting:
cookies, origin checks and generated links would point at the wrong
installation.

CI follows the same rule. Deploy smoke checks run against the application on
loopback only, so neither the workflows nor the repository variables need a
public domain. The reverse proxy, DNS and TLS in front of an instance belong to
its infrastructure, and CI does not test them or roll back because of them.

## PostgreSQL is the default database

PostgreSQL is the supported and tested database for every application.

- `DATABASE_URL` is required and has no built-in default. When it is missing,
  the application stops with an error that shows the expected shape, for
  example `postgresql+asyncpg://user:password@db:5432/exampleinator3000`;
- there is no silent SQLite fallback such as `sqlite+aiosqlite:///app.db`;
- `.env.example`, README and compose files describe a PostgreSQL setup.
  `docker-compose.yml` expects the server named in `DATABASE_URL`; a separate
  `docker-compose.local.yml` starts a local PostgreSQL `db` service that
  matches the `.env.example` URL:

  ```bash
  docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --wait db
  ```

- tests and release rehearsals run against PostgreSQL
  (`PostgresReleaseHarness`, with gates declared on `PostgresReleaseGate`).

The kit still supports SQLite: the session bundle and the migration runtime
work with a `sqlite+aiosqlite:///...` URL set explicitly, and the kit's own
tests cover them on SQLite. An application's schema, defaults and constraints
are only tested on SQLite if that application runs its own SQLite job, so an
application that promises SQLite support must add one.

Do not change the database URL of an existing installation in an application
release. Moving data between databases is an operator action, not a migration.

## Disk reserve for file-backed stores

An application that stores files on disk keeps a reserve of free space on
that filesystem. Below the reserve, writes to the store are refused with
HTTP 507 (`insufficient_storage`) and `/api/ready` answers 503 with the same
reason, so a deploy fails its smoke instead of going live on a full disk.
Reads, liveness and startup do not depend on free space.

- `DISK_RESERVE_BYTES` is the reserve as a plain, non-negative integer number
  of bytes. It is optional and defaults to 512 MiB (`536870912`). Unit
  suffixes (`512MiB`), whitespace and an empty value stop the process with an
  error that names the variable; `0` disables the reserve;
- the application reads it once at the composition root with
  `disk_reserve_bytes_from_env()` and builds one `DiskSpaceGuard` per store
  directory. An application with several stores on different filesystems may
  read one variable per store (`disk_reserve_bytes_from_env(name=...)`), and
  its `.env.example` lists each;
- size the reserve for the deployment: it must cover the largest single write
  plus whatever else shares the filesystem (the database volume, logs).
  The reserve is per filesystem and is not a per-workspace quota;
- `.env.example` lists the variable with the default; compose files pass it
  through without a different fallback;
- after restoring the database or a file store from backup (they are backed up
  by different means at different moments), run the application's file check
  (`python -m scripts.files_reconcile`, backend-kit `file_reconcile`) by hand:
  it lists rows whose file is missing (restore those files) and files no row
  names (`--delete` removes them).

## The first account: `BOOTSTRAP_CODE`

An application built with `bootstrap=bootstrap_from_env()` has no seeded
invite. While its database has no user, the first `POST /auth/register`
sends `BOOTSTRAP_CODE` as its invite code and becomes the instance's admin.

- `BOOTSTRAP_CODE` is a secret the operator picks (`openssl rand -hex 16`).
  The kit never generates one, prints it, logs it or prints a setup link;
- it is at most 64 characters, as the register request's `invite_code`; a
  longer value stops the application at startup with
  `BootstrapCodeInvalid: BOOTSTRAP_CODE is longer than 64 characters`
  (without the value) instead of starting an install nobody can register in;
- with no user and the variable unset or blank, the application refuses to
  start: `BootstrapCodeRequired: ... no users yet: set BOOTSTRAP_CODE`;
- once a user exists the variable is ignored, and while it is still set the
  application logs one warning at startup (without the value): remove it;
- a deployment that already has users needs nothing. A fresh database (a new
  install, a CI database the application starts against before anyone
  registers) needs the variable;
- `.env.example` lists it empty with a comment; it is not a Gitea secret
  that every deploy carries.

## Invite lifetime: `INVITE_TTL_DAYS`

How many days a new invite code works: a whole number, at least 1, 7 when
unset; there is no upper limit (`90`, `365` are fine). It is read when the
application starts; 0, a negative number or anything that is not a whole
number stops it: `RuntimeError: INVITE_TTL_DAYS must be at least 1, got 0`,
`RuntimeError: INVITE_TTL_DAYS must be an integer, got 'abc'`. There is no setting for it in the application, for an admin, in
code or in the invite request. `.env.example` lists it commented out, at its
default.

Everything else about registration — invite-only, open or closed, who may
create invites — is an instance setting an admin changes in the application
(table `kit_settings`), not an environment variable.

## A self-hosted ntfy on the LAN: `NTFY_ALLOWED_NETWORKS`

Each user sets their own ntfy topic URL, and the backend dials only public
addresses unless the operator opens more. An application with ntfy builds its
sender with `NtfySender(ntfy_policy_from_env(), ...)` at start-up, which reads:

- `NTFY_ALLOWED_NETWORKS`: CIDRs or addresses, separated by commas or
  semicolons, accepted in addition to public addresses whatever their class.
  Plain http is allowed to an IP address in them; a name still needs https.
  Loopback is not opened by a LAN entry: list `127.0.0.0/8` or `::1` for it
  (inside a container that is the container, not the Docker host). Cloud
  metadata endpoints (`169.254.169.254`, ...) stay refused inside any entry.
- `NTFY_BLOCKED_NETWORKS`: refused whatever else says.
- `NTFY_NAT64_NETWORKS`: only for an IPv6-only host with its own NAT64
  prefix; `64:ff9b::/96` and `64:ff9b:1::/48` are always judged by the IPv4
  address they carry.

Unset or blank means none. A bad entry stops the start:
`RuntimeError: NTFY_ALLOWED_NETWORKS must list IP networks separated by commas
or semicolons (for example 192.168.1.0/24, 10.0.0.0/8): 'lan' is not an IP network`.

A home LAN whose ntfy listens on `192.168.1.50`, with the router kept out:

```env
NTFY_ALLOWED_NETWORKS=192.168.1.0/24
NTFY_BLOCKED_NETWORKS=192.168.1.1/32
```

A user then saves `http://192.168.1.50/things` in Settings → Notifications.
Do not list the Docker network the database and its siblings live on.

## Summary for a new application

- `config.py` reads `DATABASE_URL` and `BROWSER_SESSION_PUBLIC_ORIGIN` (plus any
  other installation value) from the environment and fails when they are
  missing;
- an application with a file store reads `DISK_RESERVE_BYTES` through
  `disk_reserve_bytes_from_env()` and wires a `DiskSpaceGuard` into its writes
  and readiness;
- an application with Web Push calls `ensure_vapid_key_file()` in its
  entrypoint and reads `vapid_config_for_installation()`: the key is
  `web-push-vapid.key` beside the keyring on the `data-secrets` volume,
  created once and backed up with it; `WEB_PUSH_VAPID_PRIVATE_KEY` (a secret),
  `WEB_PUSH_VAPID_SUBJECT` and `WEB_PUSH_VAPID_KEY_FILE` override it, and no
  variable needs setting (README "Web Push notifications");
- an application with ntfy builds its sender with `ntfy_sender_from_env()`
  (or `ntfy_policy_from_env()`) at start-up and passes `NTFY_ALLOWED_NETWORKS` / `NTFY_BLOCKED_NETWORKS` (and
  `NTFY_NAT64_NETWORKS` where the deployment runs its own NAT64 prefix)
  through its compose file;
- `.env.example` lists every required variable with a placeholder, not a real
  value;
- the repository contains no deployment domain;
- local development uses PostgreSQL from `docker-compose.local.yml`.
