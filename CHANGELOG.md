# Changelog

Releases before this file existed are described in their
`release: prepare backend kit <version>` commit messages.

## 2.42.0 — 2027-01-02

A minor release for applications with a self-hosted installer. No migration.
The installer does not move uploaded files.

### Added

- When changing the upload directory, confirm the move separately. Stop
  the app, back up the database and files, copy the files to a dedicated
  directory and verify the copy. Then confirm at the prompt or pass
  `--files-moved` with `--files DIR`. The `--yes` flag alone no longer
  accepts a switch.

### Fixed

- A first installation needs a new or empty upload directory. A rerun
  can keep using a populated store. The installer rejects unsafe paths
  and distinguishes comments from quoted hashes in the stored path.
  The ownership check also refuses a store with a standard Compose
  filename at its root, including in manual setups.
- The installer rejects malformed listen addresses and an HTTP loopback
  URL using `[::1]` with the default IPv4 listener.

### Upgrading

Regenerate the installer and include it in the application release.
Check automated setups against [the installer guide](docs/installer.md),
especially first installs and changes of upload directory.

## 2.41.0 — 2026-12-28

A minor release with one addition. No migration; nothing changes for a route
that does not use it.

### Added

- `stream_request_body(request, held_bytes=...)`: reads the raw body of a route
  that writes it to disk as it arrives. Since 2.38.0 such a body counted with
  its whole size as held in memory, so while an import of more than about
  100 MB arrived, and until its request ended, other uploads and large saves
  waited and were refused with 503 after 30 s. Read this way it counts with
  what the route really keeps, 4 MiB by default. An application with such a
  route replaces `request.stream()` there. It works only inside the handler,
  after the sign-in was checked, and only for a body not read before; the
  route's size limit and the timeouts stay.
  See the README, "Request-body limits".

## 2.40.0 — 2026-12-28

A minor release with one optional setting. No migration, nothing to change.

### Added

- `EquipmentRouterConfig(test_dependencies=...)`: dependencies of the two
  connection tests alone, after `read_dependencies` and `write_dependencies`.
  A test connects to a device on the network, so an application may allow fewer
  of them, such as a few a minute. Empty by default.

## 2.39.0 — 2026-12-27

A minor release with two fixes. No migration, no new setting; an application
gets both with the version.

### Fixed

- An event stream whose client stopped reading was never checked again: the
  server waited for that client for as long as its connection stood, so after a
  sign-out everywhere the stream still held its slot, and a new one was refused.
  `event_stream` now drops a stream whose client takes nothing for
  `send_timeout_seconds` (new, 60; `None` waits as before) and closes its
  frames. A long event goes out in pieces of 16 KiB, each with that limit, so a
  slow client that keeps reading stays. uvicorn logs "ASGI callable returned
  without completing response." at ERROR for each stream dropped this way.
- A row PostgreSQL refused was written to the server log with its values.
  `hide_parameters` hid the statement's, but the error's `DETAIL` repeats the row
  ("Failing row contains (...)", "Key (email)=(...) already exists"). An engine
  made by `create_async_session_bundle` now leaves that part out of the error,
  unless it was made with `EngineConfig(hide_parameters=False)`; so do the
  migrations, which now hide the parameters as well. The message,
  the constraint, the column and the SQLSTATE stay. An application that reads
  the driver's `detail` itself no longer finds it.

## 2.38.3 — 2026-12-27

### Fixed

- Any signed-in account could stop an application in a 1 GiB container with
  five small pictures sent at once (a 165 KB PNG of 6300 x 6300, one colour).
  They were decoded one after the other, but each on the thread of its own
  request, and the allocator keeps freed memory per thread, so the memory of
  every picture stayed. `PhotoDecoder.decode` and `PhotoDecoder.portrait`
  now run on one thread kept for them, whichever thread calls; the caller
  waits as before. This covers account and workspace pictures, a single
  sign-on provider's picture (a GIF included) and every application that
  decodes with `PhotoDecoder`. Nothing has to be changed or set.

## 2.38.2 — 2026-12-26

A patch release with two fixes. No migration. The document of the single
sign-on routes changes: an application that tracks its OpenAPI document
exports it again.

### Fixed

- `POST /auth/oidc/{slug}/backchannel-logout` answers its 200 with
  `{"ok": true}` and documents it, as the kit's other routes do. The 200 had
  no body and no schema, so an application whose smoke check requires a typed
  success answer on every route (`require_response_schemas`) could not take
  the route.
- `POST /tokens` of an application without `token_scopes` refuses `scopes`
  with 422. The field was ignored, so a request for a read-only token was
  answered with one that writes. `null` and other unknown fields are still
  ignored.

## 2.38.1 — 2026-12-26

### Fixed

- A request with two `Content-Type` headers, the second one `multipart/…`, was
  parsed as JSON by FastAPI and took no share of `max_parsed_bytes`, so a
  stranger could still fill the memory 2.38.0 bounds. The first header decides
  now, as it does for FastAPI.

## 2.38.0 — 2026-12-26

A minor release: request bodies can no longer fill the memory of the process.
No migration. **It changes every application that uses
`request_body_limits`** (the default) as soon as it takes this release;
nothing has to be set. An application exports its OpenAPI document again.

### Fixed

- Anyone could stop an application without signing in: some ninety requests of
  1 MiB to any JSON route, the sign-in included, filled a 2 GiB container,
  because each body is parsed, into up to 25 times its size, before a
  dependency asks who is sending it. All bodies in flight now share two
  budgets, one for their bytes and one for what their JSON is parsed into. A
  large body waits for its turn, up to 30 s, and is then refused with 503
  `request_capacity_busy` and `Retry-After`. Small bodies never wait. While
  one waits, a body that holds room and has all but stopped arriving is refused
  with 408.
  See the README, "Request-body limits", "All bodies together".

### Added

- `RequestBodyLimits.max_held_bytes` and `RequestBodyLimits.max_parsed_bytes`
  (both 128 MiB by default, `None` switches one off) and
  `RequestBodyLimits.wait_seconds` (30).
- The OpenAPI document lists the 503 on every operation with a body.

## 2.37.0 — 2026-12-26

A minor release with one addition. No migration; nothing changes for an
application that does not use it.

### Added

- `AccessLogPolicy(secret_paths=("/by-login/{login:path}",))`: a placeholder
  that ends with `:path`, as in a route, hides the rest of the path. `{login}`
  hides one segment only, so of a value with a `/` in it, sent as `%2F`, the
  part after the slash was in uvicorn's request line. It has to come last.

## 2.36.0 — 2026-12-26

A minor release: invite links stop with their maker, and three additions. No
migration. **The first fix changes every application with workspace invite
links** (`WorkspaceManagementConfig(invite_model=...)`) as soon as it takes
this release; nothing has to be set.

### Fixed

- A workspace invite link let people in after the owner who made it was
  removed, left, got another role or had the account disabled: that person, or
  anyone with the link, joined as an editor or a viewer. Now
  - removing a member, a member leaving and a change of role revoke the unused
    links that person made in that workspace (becoming an owner again brings
    none back);
  - opening or accepting a link needs its maker to be an owner of the workspace
    with an enabled account at that moment. Otherwise it is the same `404
    workspace_invite_not_found` as a revoked one. Links an earlier release left
    behind, and links whose maker's account is gone, are covered by this;
  - the owners' list of pending links shows only links that work. A disabled
    account's links come back with the account.
- `POST /auth/oidc/{slug}/backchannel-logout` documents the body of its 400 and
  503, so an application that lists `database_busy` on its routes sees the code
  there too. An application with single sign-on routes exports its OpenAPI
  document again.

### Added

- `connected_networks()`: the networks the host is directly attached to, IPv4
  and IPv6, for `OutboundTargetPolicy(denied_networks=...)`; and
  `connected_ipv6_networks()`. `connected_ipv4_networks()` alone leaves the
  neighbours on an IPv6-enabled Docker network reachable where private targets
  are allowed.
- `BrowserSessionConfig(refresh_reuse_grace=timedelta(seconds=10))`: for that
  long after a refresh, the token it replaced gets the same successor instead
  of ending the session. A page reloaded before the new cookie arrived stays
  signed in. Off by default. See the README, "Secure browser sessions".

## 2.35.1 — 2026-12-22

A patch release: two closing lines name everything a backup needs. No
migration, and the Python package's own behaviour is unchanged. An app with
`install.toml` renders `install.sh` again.

### Fixed

- `install.sh` ends with what to back up: `.env` too, which holds the database
  password and `JWT_SECRET`.
- `secrets-reset` says to back up the new keyring together with the database,
  because the application does not start without it. It said to keep them
  apart. Whoever gets such a backup can read the encrypted values: keep it
  private.

## 2.35.0 — 2026-12-22

A minor release: a way back when the encryption keyring is lost, a coded 409
for two people who edit one record, and an access log without codes. Nothing
changes for an application that sets none of it, except that `.lan` names
count as local. No migration. An app with `install.toml` renders `install.sh`
again.

### Added

- `inator_backend_kit.secrets_reset`: `secrets-reset`, a fourth action of an
  application's secret-storage command. When the keyring is gone for good it
  lists the encrypted columns in the application's words with the number of
  stored values, and after a typed confirmation erases them, keeps the old
  keyring file aside and makes a new one, in one transaction under the
  migration lock. It stops when the keyring still opens the values.
  Applications opt in with a `SecretsReset`;
  `ensure_database_keyring(reset_command=...)` names the command where a
  start is refused. See the README, "When the keyring is lost".
- `inator_backend_kit.edit_conflicts`: `refuse_if_changed` and `mark_changed`
  answer the second of two saves with a 409 `record_changed` that says who
  changed the record and when. See the README, "Two people edit one record".
- `setup_inator_app(access_log=AccessLogPolicy())`: uvicorn's line per request
  stays, without query strings and without invite codes in paths; `secret_paths`
  adds the application's own. WebSocket lines too.
- `acquire_migration_lock(connection, config)` in
  `inator_backend_kit.migrations`, for a one-shot command that must not run
  beside a migration.

### Changed

- `http://` addresses with a `.lan` name, which many home routers give out, are
  local: the app starts with them (`BROWSER_SESSION_ALLOW_INSECURE=1`) and
  `install.sh` accepts them.

## 2.34.1 — 2026-12-22

A patch release for the setup script. No migration, and the Python package's
own behaviour is unchanged. An app with `install.toml` renders `install.sh`
again.

### Fixed

- `install.sh` on an installation without a reverse proxy (`http://` on a LAN):
  the app no longer trusts Docker's address range to name the client
  (`FORWARDED_ALLOW_IPS=127.0.0.1`). A LAN can use the same range, and a
  device there could get round the limits per address. Behind a proxy nothing
  changes. A re-run corrects an existing LAN installation, follows a switch
  between the two, and keeps a value someone chose.
- `install.sh` warns when the app is behind a proxy but its port is open to
  other machines too, and says how to close that.

### Upgrading

- An existing LAN installation gets it by running the app's new `install.sh`
  again, or by setting `FORWARDED_ALLOW_IPS=127.0.0.1` in `.env` and
  `docker compose up -d`.

## 2.34.0 — 2026-12-22

A minor release: an admin's password reset can end the API tokens, limits can
count an IPv6 network as one client, and the setup script refuses what the
app would not start with. New behaviour is opt-in except where a fix below
says otherwise. No migration. An app with `install.toml` renders `install.sh`
again.

### Added

- `POST /admin/users/{id}/password-reset` takes an optional body
  `{"revoke_api_tokens": true}`: using the code then also deletes the
  account's API tokens, as the same field of `POST /auth/password` does.
  Without it nothing changes. `inator_backend_kit.accounts set-password` has
  `--revoke-api-tokens` and says whether the tokens keep working.
  `token_revoked_on_password_change=True` still ends them every time.
- `create_auth_bundle(disable_user_fn=...)` (`AdminConfig.disable_user_fn`):
  the application's part of disabling an account, such as revoking the
  workspace invites it made, in the same transaction.
- `ipv6_prefix_client_key(64)`, for `rate_limit_client_key` and any
  `SlidingWindowRateLimiter`: an IPv6 /64 is one client. The default is still
  the full address, with which one IPv6 line is never limited.
- `ReconcileTarget(may_name_no_file=True)`: `--delete` cleans a store whose
  rows normally name no file without `--database-names-no-file`, so that the
  flag need not lift the protection of the other stores. When another store
  of the run is refused, this one is too.
- `inator_backend_kit.search.search_budget_seconds`: a dependency a test
  overrides to lift the search's time budget in an application already built.

### Fixed

- A PostgreSQL URL with libpq's TLS options (`?sslmode=require`,
  `sslrootcert`, `sslcert`, `sslkey`, `sslcrl`…), as hosted databases hand it
  out, works for the API as for the migrations; it stopped the start with
  `unexpected keyword argument 'sslmode'`. `verify-ca` and `verify-full`
  check what they say and need a root certificate (`sslrootcert=system` for
  the system's). `channel_binding=require`, which asyncpg cannot do, and
  `ssl` and `sslmode` that differ are refused by name.
- The setup script (`install.sh`), all of it for new installs and re-runs:
  - refuses a public `http://` address and a port out of range, which the app
    refused only after a five-minute wait;
  - expands a leading `~/` in the files directory; it made a directory named
    `~`;
  - keeps exported variables from overriding `.env` while it runs Compose,
    and names them; an exported `COMPOSE_PROJECT_NAME` is written to `.env`;
  - checks the external database URL with `--yes` too, says that an `@` in
    the password must be `%40`, and takes `<PREFIX>_DATABASE_URL` without
    `--database` as an external database instead of dropping it;
  - says that the image is for amd64 when the machine is not;
  - stops a first install when the bundled database's volume of an earlier
    one is there, instead of starting with a password it does not have;
  - publishes the port and listens on the network when a re-run goes from
    `https://` to `http://<LAN address>:<port>`, and says when the address
    and the published port differ;
  - fills in an unedited copy of `.env.example` instead of calling it set up,
    and names what is missing in a half-filled `.env`;
  - refuses an `--image` that is no image name;
  - hides every part of the database password, options included.
- `installer check` fails when `docker-compose.postgres.yml` does not keep the
  database in a volume named `pgdata`, which the script looks for.

## 2.33.0 — 2026-12-14

A minor release of the setup script: it named two of familyinator3000's own
things for every app. `install.toml` needs two new keys.

Migration: add `config_page` (the settings page below `docs`, such as
`reference/configuration`) and `optional_features` (such as `single sign-on,
ntfy, Web Push`) to `install.toml`, then render `install.sh` again. Without
them `load_config` refuses the file and `check` exits 2.

### Changed

- The help's and the closing lines' settings link was
  `$APP_DOCS/reference/configuration`, familyinator3000's page; Thinginator's
  is `install/configuration`, so its script linked a page that does not
  exist. The page is the value `config_page` now. The features the help and
  the closing line name are `optional_features` (the help said "the map" for
  every app, the closing line "Single sign-on, notifications"). Both keys
  are required. familyinator3000's values give its help the same text as
  before; its closing line now reads "Optional features (…) and every other
  setting: …".
- `check` now fails when the repository has `docs/` and a page the script
  links (its header's quick start, the settings page, requirements, Docker
  Compose, reverse proxy, backup and restore, accounts) has no
  `docs/<page>.md`.

## 2.32.0 — 2026-12-14

A minor release: the self-hoster's setup script, `install.sh`, moves into the
kit, so every app with the kit's Compose layout ships the same script and
none keeps its own copy. Nothing changes for an app that does not use it. No
migration.

### Added

- `inator_backend_kit.installer`: the setup script as a template
  (`installer/install.sh.in`, familyinator3000's 1.0.0 script with its app
  block turned into values) and `python -m inator_backend_kit.installer
  render|check install.toml`. `render` prints, or with `-o` writes (mode
  755), the app's script; `check` exits 1 when the committed `install.sh` is
  not the template with the app's values (it prints the difference), when
  the values contradict `docker-compose.yml` or `docker-compose.postgres.yml`
  (port, file directory, image, keys volume, the bundled database's names),
  or when `version_from` names a pyproject with another version. Values are
  checked against narrow patterns, since each goes into the script as it is.
  The closing backup advice names the app's keys volume (`keys_volume`)
  instead of familyinator's `data-secrets`. See
  `docs/installer.md` for the keys and the Compose layout the script
  expects. The rendered script needs kit 2.31.0+ in the app for
  `--other-urls` (`BROWSER_SESSION_ALLOWED_ORIGINS`).
- The script's tests move with it: `tests/test_installer_script.py` runs the
  script rendered for an example app (`tests/installer_app/`) without
  questions, as familyinator3000's own tests did, and shellchecks it. The
  test extra adds `shellcheck-py`.

## 2.31.0 — 2026-12-13

A minor release: a browser-session request from an origin the app does not
allow gets a coded 403 that names the app's address (the sign-in page of
`@inator3000/ui-kit` 3.4.0 offers to open it), the server logs each refused
origin once, and `BROWSER_SESSION_ALLOWED_ORIGINS` lists other addresses an
install is reached at. The 403's `detail` changes from a string to an object;
see Changed. No migration.

### Added

- `BROWSER_SESSION_ALLOWED_ORIGINS`: other addresses an install is reached
  at, comma-separated (spaces around the commas ignored, empty means none),
  read by `browser_session_config_from_env`. Each is checked like
  `BROWSER_SESSION_PUBLIC_ORIGIN` (HTTPS, or with
  `BROWSER_SESSION_ALLOW_INSECURE=1` an exact local/LAN http origin), and a
  bad one stops the process with a message that names the variable. They join
  the `allowed_origins` passed in code and only pass the origin check: the
  public origin stays the address for links, invites and single sign-on.
  `BrowserSessionConfig.allowed_origins` had no variable, so an install with
  two LAN addresses could not be configured without code.
- `inator_backend_kit.auth.ORIGIN_NOT_ALLOWED` (`"origin_not_allowed"`), the
  code of the origin refusal below; the OpenAPI document lists it next to the
  plain «Origin header required» 403.
- A refused origin is logged once as a warning (again after an hour at the
  earliest, at most 20 lines an hour, 256 origins remembered), naming the
  browser's origin and the app's address and what to set:
  `refused browser origin 'http://127.0.0.1:9100'; the app's address is
  'http://localhost:9100' (BROWSER_SESSION_PUBLIC_ORIGIN; list other
  addresses in BROWSER_SESSION_ALLOWED_ORIGINS)`; for an address derived from
  the request it points at the reverse proxy (FORWARDED_ALLOW_IPS). Nothing
  else from the request is logged.

### Changed

- The 403 for a browser-session request whose `Origin` is not allowed, or
  does not parse, has a coded detail instead of the string
  `"Origin not allowed"`: `{"code": "origin_not_allowed", "message": "Origin
  not allowed", "params": {"origin", "expected_origin", "source"}}`. `origin`
  is the browser's normalised origin (null when it does not parse),
  `expected_origin` the public origin, or without one the origin derived from
  the request, and `source` says which (`configured` or `request`). A client
  that shows `detail.message`, as `@inator3000/ui-kit`'s `ApiError` does,
  shows the same words; one that compared `detail` with the string must read
  `detail.code`. No application, ui-kit or ci-kit compared it (checked on
  every main branch). A missing `Origin` keeps `{"detail": "Origin header
  required"}`.
- `BROWSER_SESSION_PUBLIC_ORIGIN` with a comma stops the process with
  «BROWSER_SESSION_PUBLIC_ORIGIN takes one address; put the others in
  BROWSER_SESSION_ALLOWED_ORIGINS» instead of «Invalid browser session
  origin».
- `.github/workflows/publish.yml` comments: the `pypi` environment admits
  only `v*` tags and has no required reviewer (2.30.3 published without an
  approval); one can be added as a second check that waits for the tag's own
  Gitea run.

## 2.30.3 — 2026-12-12

The first release on PyPI, as `inator-backend-kit`, built and published from
the GitHub mirror with PyPI trusted publishing and attestations. Releases up
to 2.30.2 stay on the maintainers' index only. The code and the API are those
of 2.30.2. No migration.

### Added

- `.github/workflows/publish.yml`: on the GitHub mirror, a `v*` tag (or a run
  by hand from a tag) is built, checked with `twine check --strict`, installed
  into an empty environment (plain and with the `photos` extra) and imported,
  then published to PyPI by `pypa/gh-action-pypi-publish` through PyPI trusted
  publishing (OIDC, in the `pypi` environment; no PyPI token). It refuses a tag
  that is not `v<version>` on main. Gitea does not run it (it reads
  `.gitea/workflows` only, and the job is limited to github.com). It runs no
  tests: pytest, the PostgreSQL suites, ruff and compileall run on Gitea, and
  a `v*` tag reaches GitHub only after its commit's `release-ready` is green
  (the mirror below). That status is usually already green from the main run,
  so the `pypi` environment's reviewer is the gate that waits for the tag's own
  Gitea run: approve only once that run, its `publish` job included, is green.
  The job installs only the `release` dependency group (twine, from
  `uv.lock`).
- `.gitea/workflows/mirror-github.yml`: after each push to main and each tag,
  pushes main (plain) and the tags (forced; deletions followed) to
  github.com/inator3000/backend-kit, nothing else (no other branch, no
  `refs/pull/*`), with the organisation's `XGITHUB_MIRROR_TOKEN` secret. A `v*`
  tag whose commit has `.github/workflows` waits until the commit's
  `release-ready` status is green. Without the secret, or without the GitHub repository, it
  leaves a notice and pushes nothing.

### Changed

- README "Install": `uv add inator-backend-kit` / `pip install
  inator-backend-kit` from PyPI, no index setting or token; the extras; which
  release is the first on PyPI; the source link. `[project.urls]` names
  github.com/inator3000/backend-kit and its changelog.

## 2.30.2 — 2026-12-11

A patch release: `GET /search` refuses a text no database compares. No
migration.

### Fixed

- `GET /search?q=` with a NUL (or a lone surrogate) answers the usual 422
  naming `q` (the kit's character policy, `storable_text`) before any
  provider is asked. Before, the search ran: on PostgreSQL every provider
  failed on the NUL in its parameter and its group answered `unavailable`.

## 2.30.1 — 2026-12-11

A patch release that prepares the kit for publishing its source. No API
change.

### Added

- `LICENSE`: MIT. `pyproject.toml` says `license = "MIT"` (SPDX) with
  `license-files = ["LICENSE"]`, so the wheel and the sdist carry it.

### Changed

- README: installing names the package index generically (`<INDEX_URL>`, to
  be filled in once the public index is chosen) and has a Licence section.
- docs/deployment-configuration.md's example production host is
  `https://<name>.example.org`.
- Tests use neutral account names (`jordan`, `casey`, `sam`; same length and
  order as the old ones); comments keep their reasons without naming who asked
  or which review round found them. One docstring example in `workspaces`
  (`"casey's home"`).

## 2.30.0 — 2026-12-08

### Added

- `python -m inator_backend_kit.accounts <module>:<bundle> create|set-password|list`, an
  operator command for the app container (README, "Accounts from the command line"). An
  install's first account no longer needs the bootstrap code over HTTP, and an operator can
  set a forgotten password without the admin page.
  - `create --username NAME [--admin]` makes the account as `/auth/register` does: the same
    rules, `after_register_fn`, one transaction. The first account of an empty install is
    the admin and claims it, so `BOOTSTRAP_CODE` opens nothing afterwards.
  - `set-password --username NAME` ends what `/auth/password-reset` ends: sessions, push
    subscriptions, and API tokens under `token_revoked_on_password_change`.
  - `list` prints the usernames, admin flags and creation times.
  - The password comes from a no-echo prompt asked twice, or from `--password-stdin`. It is
    never an argument and never printed. Each refusal has its own exit status (3 taken,
    4 unknown, 5 rules, 6 database).
- `AuthBundle.accounts` (`AccountOperator`). Registration, the password reset and the
  command share one `AccountRules`, so the command has no second account code.

## 2.29.0 — 2026-12-03

### Changed

- A new account starts with its sign-up's locale as `detected_locale` and its sign-up's
  `X-Timezone` as `detected_time_zone`. Its Auto dates are then in its way, on its clock,
  before its browser's first report. Without this, a notice written between the sign-up and
  the first signed-in load said `2 Dec 2026` (in UTC) for good instead of `Dec 2, 2026`.
  That covers a digest or rule run, and accounts made by SSO, an invite or an API client.
  `/auth/register` (open sign-up, an invite, the bootstrap claim) and the first single
  sign-on store both in the registration's transaction.
  - The locale comes from the body's new optional `locale` (for API clients; a malformed one
    answers 422), else from the request's `Accept-Language`, which every browser sends.
  - The zone comes from `X-Timezone`, which the UI kit's API client sends. An SSO first
    sign-in has the locale only.
  - Choices are never touched, and the browser's reports replace both as before. With no
    usable language or zone, nothing changes for it.
  - Applications pass `preferences_me_extra(...)` as `me_extra_fn`, and the routes find the
    table through it, so no application code changes. `AuthConfig.preferences_model` names
    the table otherwise.
  - `RegisterIn` gains `locale`: regenerate the OpenAPI contract on repin.
- New in `preferences`: `accept_language_locale`, `signup_locale`,
  `SQLPreferences.seed_detected`, `PREFERENCES_MODEL_ATTRIBUTE`.

## 2.28.0 — 2026-12-03

### Changed

- A new account's personal workspace is now "<name>'s home" ("shinji's
  home"), not "<name>'s workspace": the workspace switcher shows the shorter
  name whole where it cut the longer one. A user with neither a display name
  nor a username gets "My home" instead of "My workspace".
  `default_personal_workspace_name` returns the new name; an application that
  passes its own `personal_workspace_name` is unaffected. Only workspaces
  created from now on are named this way: no existing workspace is renamed
  and there is no data migration.

## 2.27.0 — 2026-12-03

### Added

- Daily notices (`notifications.daily`): `DailyNotices` tells each account,
  once a day at the time it picked (09:00 by default) on its Preferences
  zone's clock, what the application's `tell` says for each of its
  workspaces. The kit runs the look (`DAILY_JOB`, every 300 s, from
  `periodic_jobs()` when `notifications_for_installation(..., daily=...)`),
  the after-midnight late look, the per (account, workspace, day) claim in
  the same transaction as the notifications, and skips disabled accounts
  and workspaces already told that day. The zone: chosen, the browser's,
  the zone saved with the quiet hours where a window is set, else
  `default_time_zone` (the ladder of quiet hours and a notification's dates,
  with its own bottom). The UI is `@inator/ui-kit`
  2.52.0's "Time of the day's notices" row (ui-kit #410).
  New mixins `DailyNoticeSettingsMixin` (`user_id`, `send_at`) and
  `DailyNoticeStateMixin` (`user_id`, `workspace_id`, `last_sent_on`) take
  Thinginator's existing tables without a migration.
- The notification preferences answer `daily: {send_at, time_zone}` (null
  without daily notices) and take `daily: {send_at}`; error code
  `notification.daily_unavailable`.
- `preferences.preferred_time_zone(chosen, detected, default)` and
  `account_time_zone(db, model, user_id, default)`: the Preferences zone
  rule in one place.

### Changed

- With `preferences_model`, quiet hours are held on the user's Preferences
  zone (chosen, else their browser's); the zone saved with them is the
  fallback, and `quiet_hours.time_zone` answers the zone actually used.
  Without `preferences_model` nothing changes.

## 2.26.0 — 2026-11-30

### Added

- `postgres_schema_database`: a PostgreSQL database of its own for each test
  that already holds the application's schema and no rows. The schema is
  built once per session (per xdist worker) into a template, by the builder
  the application returns from the session fixture `postgres_schema_builder`
  (`metadata_schema_builder(Base.metadata)`, or a function that runs
  `migrate_test_database`); each test gets a copy (`CREATE DATABASE ...
  TEMPLATE`), so rows and schema changes a test leaves never reach the next.
  A test that built its schema with `create_all` on `postgres_database`
  saves that build and the `drop_all` after it.
- `ScratchDatabases` (session fixture `postgres_test_databases`): the
  session's templates and scratch databases, for tests that need more than
  one database or a schema of their own (`create(build, key=...)`).
- `create_test_database(..., template=name)` copies a database made earlier.

### Changed

- `postgres_database` is a copy of an empty template built once per session,
  still empty and still its own per test; the Unicode check of a new
  database runs once per session instead of once per test.
- Scratch databases are dropped on a thread of their own, at most 8 waiting,
  and the last of them when the session ends: `DROP DATABASE` waits for a
  checkpoint, which a test no longer waits for (thinginator's PostgreSQL
  leg wrote 1534 forced checkpoints for 1543 tests). A database a test used
  can therefore still exist for a moment after that test; one a failed drop
  left behind fails the session's last teardown.

## 2.25.0 — 2026-11-30

### Added

- Signing out of a session that single sign-on started signs out at the
  provider too (OpenID Connect RP-Initiated Logout 1.0): `POST /auth/logout`
  answers `provider_logout_url`, the provider's `end_session_endpoint` with
  `client_id` and `post_logout_redirect_uri` (the login page), and ui-kit's
  sign-out sends the browser there. On by default; `OIDC_LOGOUT_AT_PROVIDER=off`
  signs out of the application only. A password session, a provider without
  an end-session endpoint, or a session table without
  `BrowserSessionSignInMixin` answer `null` and sign out as before. No
  migration. In Authentik leave *Post logout redirect URIs* empty to get its
  "You've logged out" page (docs/oidc.md, "Signing out").
- `provider_client_for(oidc)`: the application's one `OidcProviderClient`,
  whose discovery and JWKS caches sign-in and sign-out share;
  `create_oidc_routers(provider_client=)` and `provider_logout_for(client=)`
  take it (default: one made from the `OidcConfig`). The sign-out waits at most
  3 s for the provider's discovery document, then signs out of the application
  only.
- `FakeOidcProvider.delays` (`{"discovery": 30}`): an endpoint answers only
  after so many seconds, for tests of a slow provider.
- Back-channel logout (OpenID Connect Back-Channel Logout 1.0):
  `POST /auth/oidc/<slug>/backchannel-logout` takes the provider's signed
  `logout_token` (JWKS signature, `iss`, `aud`, `iat`, `exp`, `events`, no
  `nonce`, `jti` once, `sub`/`sid`) and ends the browser sessions it names.
  New optional `BrowserSessionOidcMixin` (`oidc_sid`, nullable, indexed; a
  migration that adds it): single sign-on records the ID token's `sid`, and a
  logout naming it ends exactly those sessions; without it the `sub`'s
  single sign-on sessions end. In Authentik: provider *Logout URI* =
  `https://<app>/api/auth/oidc/sso/backchannel-logout`, *Logout Method*
  Back-channel (also sent when a user is deactivated).
- `FakeOidcProvider.logout_token(...)` and `authorize(..., sid=...)`.
- `OIDC_SYNC_EMAIL` (off by default; `OidcConfig.sync_email`): each single
  sign-on copies the provider's verified email (`email_verified: true`) to
  the account, unless another account has it in any letter case (kept and
  logged). After the sign-in commits: it never fails one. Authentik 2025.10+
  sends `email_verified: false` by default (docs/oidc.md).
- Roles from the provider's groups (`OIDC_GROUPS_CLAIM`, default `groups`),
  strict as in Grafana, Gitea and Portainer: `OIDC_ALLOWED_GROUPS` refuses a
  single sign-on, link or auto-registration outside them with `not_allowed`,
  and one whose token has no groups claim with `groups_missing`;
  `OIDC_ADMIN_GROUPS` makes the admin role of an account signing in with
  single sign-on mirror the groups exactly (no exception for the bootstrap
  or last admin), changes nothing when the claim is missing, and logs each
  change at WARNING with the groups seen. Password sign-ins change no role.
  A sign-in `OIDC_ALLOWED_GROUPS` refuses still takes the admin role from an
  account outside the admin groups, never gives it. A claim that is not a
  list of names (or a list with no name in it) counts as missing.
  No schema change. Both unset: nothing changes.
  `FakeOidcProvider.authorize(..., groups=[...])`.

## 2.24.0 — 2026-11-30

A minor release: `/auth/me` can say whether the avatar is the one single
sign-on sent. No migration; an application opts in with one argument.

### Added

- `avatar_me_extra(..., oidc=sso)`: with the application's `OidcConfig`,
  `/auth/me` also has `avatar_source` and `avatar_sso_label`, in its
  OpenAPI schema too. `"sso"` (with the provider's `OIDC_BUTTON_LABEL`)
  while the avatar is the provider's picture and the next sign-in would
  bring it back if removed (this account's identity of the configured
  issuer recorded it, the provider is enabled, `OIDC_SYNC_PICTURE` on);
  `"upload"` for any other avatar, whose removal sticks; null without one.
  Without `oidc`, `/auth/me` is unchanged. `avatars.avatar_source()` gives
  the same for any account. Meant for ui-kit 2.47.0's
  `SettingsAccountPage` (`avatarSource`, `avatarSsoLabel`), which marks a
  synced picture and offers no Remove for it.

## 2.23.2 — 2026-11-29

A patch release: a large ID token, as Authentik sends one with an uploaded
avatar, no longer fails the sign-in. No migration; nothing to change in an
application.

### Fixed

- An ID token made large by its claims signs in: Authentik sends an
  uploaded avatar as a `data:` URI in `picture`, and an image of a few
  hundred KB made a token past joserfc's default cap (about 128 KB), so
  every sign-in of that account failed with `sso_error=token_invalid`
  (`signature: ExceededSizeError`). The ID token may now be up to 1 MiB
  (`MAX_ID_TOKEN_BYTES`), and its picture becomes the avatar as any `data:`
  picture does. A larger token is still refused as `token_invalid`, logged
  as "the ID token is larger than … bytes".
- The token response, until now read whole whatever its size, is read up to
  4 MiB (`MAX_TOKEN_RESPONSE_BYTES`: the ID token and Authentik's access
  token, which carries the same claims) and refused as `token_invalid`
  past it.

### Added

- `FakeOidcProvider.access_token_with_claims`: the access token as
  Authentik hands it out, a JWT with the ID token's claims.

## 2.23.1 — 2026-11-29

A patch release: the provider's picture as Authentik sends it. No
migration; nothing to change in an application.

### Fixed

- A `data:` picture (`data:image/png|jpeg|webp|gif;base64,...`) is read in
  place, without a connection, within the same size cap and decode checks;
  2.23.0 refused it as not `https`. The identity's `picture_url` keeps its
  fingerprint (`data:<type>;sha256=<hex>`), which fits the column.
- SVG, as a `data:` URI (Authentik's generated initials) or as an answer, is
  never stored and counts as no picture: the avatar stays and nothing is
  logged as a warning (2.23.0 warned "not a picture").
- A Gravatar URL is fetched with `d=404`, so an address without a Gravatar
  is no picture instead of Gravatar's default image becoming the avatar.
  No picture is remembered for the day (UTC) on the identity's
  `picture_url`, so the same URL is asked at most once a day.
- A GIF picture becomes its first frame (the upload decoder takes no GIF).
- docs/oidc.md said Authentik's default `profile` scope sends no `picture`;
  it does, from its Avatars setting.

### Added

- `OidcConfig.picture_resolve`: the picture policy's resolver, for tests.

## 2.23.0 — 2026-11-29

A minor release: the single sign-on provider's picture becomes the account
avatar. Additive: no migration is required; an application that wants it
adds two nullable columns.

### Added

- At each single sign-on (sign-in, auto-registration, link) whose ID token
  has `picture`, the kit fetches it and stores it as the account's avatar
  through the upload pipeline (Pillow, square, 256 px WebP without
  metadata). An avatar the user uploaded always wins and is never replaced;
  once deleted, the next sign-in brings the provider's picture back. The
  same URL is not fetched twice; a new URL replaces the provider's avatar.
  On by default where the application has both tables:
  `OidcIdentityPictureMixin` on the identity model (`picture_url
  VARCHAR(2048)`, `picture_sha256 VARCHAR(64)`, both nullable) and an avatar
  model, from `create_auth_bundle(avatar_model=...)` or
  `OidcConfig.avatar_model`. Without either, sign-in works as before.
- The fetch treats the URL as a stranger's (`inator_backend_kit.oidc.pictures`):
  `https` only; every hop's addresses judged by an `OutboundTargetPolicy`
  (no loopback, private, link-local or metadata address) and the judged
  address dialled; at most 3 redirects, 5 s in all, 5 MB counted as it
  streams; an `image/*` answer that decodes as a picture; no cookie,
  credential or proxy. Nothing about it fails a sign-in: a refusal is a
  warning naming the host, never the URL, and the previous avatar stays.
- Settings: `OIDC_SYNC_PICTURE` (on; `off` switches it off),
  `OIDC_PICTURE_ALLOW_HTTP` (off; development only),
  `OIDC_PICTURE_ALLOWED_NETWORKS` / `_BLOCKED_NETWORKS` / `_NAT64_NETWORKS`
  (a provider on the LAN). `OidcConfig` takes the same as `avatar_model`,
  `sync_picture`, `picture_policy`, `picture_allow_http`,
  `picture_timeout_seconds` and `picture_max_bytes`.
- `VerifiedIdentity.picture`: the ID token's `picture` claim.
- `SQLAvatars.put(..., only_while=)`: store a picture only while the owner's
  is still the given digest (None: only while there is none), in the same
  statement; `put` returns whether the owner's picture is now the new one.
- `create_oidc_routers(..., avatar_model=)`, which `create_auth_bundle`
  fills with its own `avatar_model`; the application's `OidcConfig` is used
  as it is (not copied), and its picture settings are read at each sign-in.

### Upgrading

- Nothing is required. For the provider's picture, add
  `OidcIdentityPictureMixin` to the identity model with its add-only
  migration (docs/oidc.md, "In the application", step 4) and pass
  `avatar_model=` to `create_auth_bundle` (applications with the admin's
  avatar column already do). With exactly those column types autogenerate
  stays clean. Authentik's default `profile` scope sends `picture`
  (docs/oidc.md, "The provider's picture").

## 2.22.0 — 2026-11-29

A minor release: an API token's creator picks the workspace it acts in, and
the token list can span every workspace. No migration; an application that
changes nothing keeps today's routes, apart from the new optional field.

### Added

- `POST /tokens` takes an optional `workspaceId` (`workspace_id`): the
  workspace the token acts in. It passes the same membership and role rule
  as the current workspace, through the application's own
  `get_current_workspace`: a non-member gets the dependency's 404
  `workspace_not_found` (no existence oracle), a refused role its 403
  `workspace_read_only`. Omitted, the token acts in the current workspace as
  before. Offered when that dependency is one the kit built all the way down
  (`make_get_current_workspace`, optionally under
  `make_require_workspace_roles`); a hand-written one, or a role gate over a
  hand-written one (dashinator3000, netruninator3000 today), gets no field
  and the router works as before.
- `TokensConfig.every_workspace` (`create_auth_bundle(token_every_workspace=)`):
  `GET /tokens` lists, and `DELETE /tokens/{id}` revokes, the caller's tokens
  in every workspace they are still a member of, without `X-Workspace-ID`,
  past a session bound to one workspace. Membership only: the dependency's
  role rule does not apply to them (a viewer revokes their own token). Needs
  the same kit-built dependency. Opt-in, because the ui-kit token
  page of an application that does not pass its workspaces shows no
  Workspace column, and its list would mix workspaces unlabelled.
- `workspace_resolution(dependency)` / `WorkspaceResolution`: the rule a
  kit-built workspace dependency applies, callable for a workspace ID the
  route found elsewhere than the header.

## 2.21.0 — 2026-11-28

A minor release: the single sign-on identity table without the HTTP side. No
migration; nothing else changes.

### Added

- `inator_backend_kit.oidc_models` (`UUIDv7OidcIdentityMixin`,
  `IntegerUserOidcIdentityMixin`), loading no FastAPI. Importing
  `inator_backend_kit.oidc.models` runs the `oidc` package, whose routers load
  FastAPI, so an application whose application layer imports its ORM models
  and must stay transport-free (movieinator3000's
  `test_pure_application_imports_do_not_require_runtime_environment`,
  moneyinator3000's import closure) builds `OidcIdentity` on
  `oidc_models`, as it builds `UserAvatar` on `avatar_models` (2.17.0).
  `inator_backend_kit.oidc` and `inator_backend_kit.oidc.models` still export
  the same classes, so an application that imports them from there changes
  nothing.

## 2.20.0 — 2026-11-28

A minor release: an application can hand on, or refuse, what a removed or
leaving member still holds before the membership row goes. No migration;
additive (nothing changes for an application that sets no new hook).

### Added

- `WorkspaceManagementConfig.before_member_removed(db, workspace_id,
  user_id, actor_id)`: runs in the removal's transaction (an owner's
  `DELETE /workspaces/{id}/members/{uid}` and a member leaving), after the
  kit's own checks and before the membership row is deleted. Hand on rows
  that reference the membership — a `RESTRICT` foreign key to
  `(workspace_id, user_id)` would otherwise refuse the delete, a 500 — or
  refuse (raise a semantic error, e.g. `ConflictError`, registered in the
  app's catalog); `actor_id` is who asked. It runs under the workspace's
  lock: database work only.
  `on_member_removed` still runs after the delete. Found by
  dashinator3000, whose plugin instances' owner must be a member.

## 2.19.3 — 2026-11-28

A patch release: an application's shutdown no longer waits for the
browser-session cleanup. No migration; repin and relock.

### Fixed

- `create_auth_router`'s browser-session cleanup loop stops when the
  lifespan cancels it even if the cancel lands inside a batch's database
  work and the driver turns it into its own error (SQLAlchemy's
  `PendingRollbackError` from the rollback) or swallows it: the loop checks
  for a pending cancel after every batch, before it sleeps, and logs no
  error while cancelling. Before, it logged "Browser-session cleanup
  failed", slept its whole `cleanup_interval`, and the lifespan's exit
  awaited it that long (dashinator3000's lifespan test hung on it).

## 2.19.2 — 2026-11-28

A patch release: single sign-on's routes refuse a slug they cannot carry. No
migration; repin and relock.

### Fixed

- `GET /auth/oidc/{slug}/start`, `GET /auth/oidc/{slug}/callback` and
  `POST /auth/oidc/{slug}/link` take only a slug of 1 to 32 lowercase letters,
  digits, `-` and `_` (`SLUG_PATTERN`), and answer anything else with a 422
  naming `path.slug`. A slug with a control character (`/auth/oidc/x%00y/callback`)
  reached the state cookie's `Path` and Python's `http.cookies` raised, so the
  callback answered 500 to anyone, signed in or not, with single sign-on on or
  off. Found by cheatinator3000's storable-text walk.
- `ProviderSettings` refuses such a slug with a `ValueError` naming it, so a
  provider made by `sso_settings_from_env(slug=...)` or passed to
  `oidc_config_from_env(provider=...)` stops startup instead of answering 422
  on every route. The default `sso` is unchanged, so the callback URL to register at the provider stays
  `<origin>/api/auth/oidc/sso/callback`.

## 2.19.1 — 2026-11-28

A patch release: the `photos` extra now brings the form parser its upload
routes need. No migration; repin and relock.

### Fixed

- The `photos` extra depends on `python-multipart`. `avatars` and
  `workspace_avatars` read their uploads as `multipart/form-data`, but only
  the kit's own `test` extra installed a parser, so an application that
  installed `inator-backend-kit[photos]` and nothing else answered every
  avatar or workspace picture upload with 500 (Starlette's "python-multipart
  must be installed" assertion). Found on fitnessinator3000, whose lock had
  no python-multipart. An application that declares python-multipart itself
  can keep or drop that line.
- The release build installs the wheel with only the `photos` extra into a
  fresh environment and uploads an avatar through the kit's route
  (`scripts/smoke_photos_extra.py`), so a missing upload dependency fails
  the kit's CI instead of an application's production.

## 2.19.0 — 2026-11-28

A minor release: the viewer's "today" in every app. No migration; nothing
changes until an application calls it.

### Added

- `inator_backend_kit.preferences`: `TIME_ZONE_HEADER` (`X-Timezone`, which
  ui-kit 2.40.0 (ui-kit #385) sends on every request; earlier ui-kits send
  none), `header_time_zone(request)`,
  `request_time_zone(request, preferences=None)`,
  `request_today(request, preferences=None, now=None)`,
  `today_in(zone, now=None)` and
  `create_request_time_zone_dependency(PreferencesRouterConfig(...))`. The
  zone a request's days count in is the account's chosen `time_zone`, else a
  valid `X-Timezone`, else `detected_time_zone`, else UTC; a header naming no
  IANA zone is ignored, never a 4xx/5xx. Wherever a route computes "today" or
  a day's bounds, use these instead of an application's own header parsing
  (familyinator3000 had its own). See
  `docs/preferences.md` "The viewer's today".

## 2.18.0 — 2026-11-28

A minor release: a former member's open connections can be closed once their
removal committed. No migration; nothing changes for an application whose
`on_member_removed` returns nothing.

### Added

- `workspace_management`: `on_member_removed` may return a coroutine
  function (`AfterCommit`), run to its end once the removal (or the leave)
  committed, even when the request is cancelled meanwhile, as
  `before_delete`'s.
  An application that streams a workspace live (cheatinator3000's radar)
  closes the former member's connections there: closed inside the
  transaction, a reconnect could still find the membership before the
  commit and keep watching.

### Fixed

- `workspace_management`: the work `before_delete` hands back (files on disk)
  runs to its end when the request is cancelled after the delete committed
  (a client disconnect, a shutdown); the cancellation is raised after it.
  `anyio.CancelScope(shield=True)` did not hold back the task's own
  `cancel()`, so the files of a deleted workspace could stay behind.

## 2.17.0 — 2026-11-28

A minor release: the workspace invite and picture tables without the HTTP
side. No migration; nothing else changes.

### Added

- `inator_backend_kit.workspace_management_models`
  (`UUIDv7UserWorkspaceInviteMixin`, `IntegerUserWorkspaceInviteMixin`,
  `INVITE_NOTE_MAX`) and `inator_backend_kit.avatar_models`
  (`UUIDv7UserAvatarMixin`, `IntegerUserAvatarMixin`, `WorkspaceAvatarMixin`,
  `AVATAR_MAX_STORED_BYTES`), loading no FastAPI. An application whose
  application layer imports its ORM models and must stay transport-free (an
  import-closure rule: moneyinator3000's) builds `WorkspaceInvite`,
  `WorkspaceAvatar` and `UserAvatar` on these, as it builds
  `UserPreferences` on `preferences_models` (2.14.0).
  `workspace_management`, `workspace_avatars` and `avatars` still export the
  same names, so an application that imports them from there changes nothing.

## 2.16.3 — 2026-11-28

A patch release: Settings → Workspace's text is text a database can store. No
migration; nothing to change in an application.

### Fixed

- `workspace_management`: a workspace name, an invite note and the typed
  confirmation of a delete now pass the kit's text policy (`bounded_string`):
  a NUL is `422 text_unstorable` naming the field. On PostgreSQL a name or a
  note with a NUL passed validation and failed its insert with a 500. A name
  and a note are one line, so a line break or another control character is
  `422 text_not_single_line` (the ui-kit's dialogs send one line). Found by
  steaminator3000's walk of every request field.

## 2.16.2 — 2026-11-28

A patch release: listing pictures uses no deprecated SQLAlchemy API. No
migration; nothing to change in an application.

### Fixed

- `avatars` (`avatar_urls`, and so the members' pictures in
  `workspace_management` and each workspace's picture in `/auth/me` and
  `GET /workspaces` with `workspace_avatars`) read the digests through
  `Result.tuples()`, deprecated since SQLAlchemy 2.1. An application whose
  tests turn `SADeprecationWarning` into an error (healthinator3000) failed
  every request that lists a picture. The rows are unpacked directly.

## 2.16.1 — 2026-11-28

A patch release: a deadlock or a serialization failure answers the retryable
`503 database_busy` instead of a 500. No migration.

### Migrating

- An application on PostgreSQL that does not declare it yet adds
  `declare_dependency_error_responses(get_db, DATABASE_BUSY_RESPONSE)` and
  regenerates its OpenAPI document: a deadlock needs no timeout, so every
  PostgreSQL application can answer 503 now. The kit does not list it by
  default, so the OpenAPI document of an application changes only when it
  declares it.

### Fixed

- `is_database_busy` (and so `make_database_busy_handler`, which
  `setup_inator_app` installs) also takes SQLSTATE 40P01
  (`deadlock_detected`) and 40001 (`serialization_failure`): PostgreSQL rolled
  the request's transaction back so another could finish, and the same
  request succeeds a moment later. They were a bare 500. Found where a
  workspace delete (`workspace_management`, which locks the workspace row and
  cascades into its rows) meets a write that holds one of those rows and then
  inserts another (cookinator3000 #100).
- `tests/test_workspace_management_postgres.py` also pins that an invite made
  while its workspace is being deleted waits for the workspace row and is
  refused (`404 workspace_not_found`).

## 2.16.0 — 2026-11-28

A minor release: the routes Settings → Workspace runs, so an application
no longer writes its own. An application that mounts the invite routes adds a
`workspace_invites` table (its migration is in `docs/workspace-management.md`);
without them, no migration.

### Added

- `inator_backend_kit.workspace_management`:
  `create_workspace_management_router(WorkspaceManagementConfig(...))` with
  `POST /workspaces`, `GET`/`PATCH`/`DELETE /workspaces/{id}`,
  `PATCH`/`DELETE /workspaces/{id}/members/{user_id}` (an owner removes a
  member, a member leaves), `POST /workspaces/{id}/invites`, `DELETE
  /workspaces/{id}/invites/{invite_id}`, `GET /workspace-invites/{code}` and
  `POST /workspace-invites/{code}/accept`. A non-owner manages nothing
  (`403 workspace_owner_required`); the only owner is not demoted, removed or
  let go (`409 workspace_last_owner`); a personal workspace stays its owner's
  (`409 workspace_personal`); an API token manages no workspace. The detail
  gives each member `can_remove`, `can_change_role` and the reasons they are
  off (ui-kit `SettingsMember`). Hooks: `on_create`, `before_delete`,
  `on_member_removed`, `detail_extra`.
- `UUIDv7UserWorkspaceInviteMixin` / `IntegerUserWorkspaceInviteMixin`: an
  invite link kept as its code's SHA-256, good once, 1–30 days.

## 2.15.1 — 2026-11-28

A patch release: the PostgreSQL release gate no longer tells a fresh
install and an upgraded database apart by the slots of dropped columns. No
migration; nothing to change in an application.

### Fixed

- `PostgresReleaseGate` schema signatures (`SameSchemaAs`, "schema matches
  fresh") record a column's place among the table's live columns instead of
  its `attnum`. An upgraded database keeps the slot of every column a
  revision dropped, so a column a later revision adds had a higher `attnum`
  there than on a fresh install, and the gate refused two identical schemas
  (movieinator3000: `browser_sessions`' backend-kit 2.10 session columns).
  The same columns in another order are still a difference.

## 2.15.0 — 2026-11-28

A minor release: the migration runtime can run a SQLite upgrade with
foreign-key enforcement off. No migration; nothing changes for an
application that does not pass the new argument.

### Added

- `AlembicMigrationRuntime(..., sqlite_foreign_keys=False)`: the runtime's
  SQLite connections open with `PRAGMA foreign_keys=OFF`, before the
  upgrade's `BEGIN` (SQLite ignores the pragma inside a transaction). For an
  application whose revisions rebuild parent tables (Alembic batch
  `recreate="always"`), which enforcement turns into cascading deletes or a
  refusal; it already passes `run_alembic_env(sqlite_foreign_keys=False)`
  for the engine Alembic opens itself. The upgrade stays one transaction
  (1.14.0: a failed revision leaves nothing behind), and before it commits
  the runtime runs `PRAGMA foreign_key_check` (the procedure's last step):
  an upgrade that left new violations is refused and rolled back; ones that
  were there before it are left alone. A violation is told by the row's
  primary key and the foreign key's columns, not by rowid and fkid: a rebuild
  that renumbers them does not make an old orphan new, and removing one
  orphan does not pay for another (a row with no primary key to name it, as
  in a table without one or a WITHOUT ROWID table, is counted per foreign
  key). A revision that renames the child table or the foreign key's column,
  or changes the orphan row's primary key value, makes an old orphan count as
  new and is refused:
  clean the orphan up first (or in the same revision). Since 1.14.0
  an `env.py`
  cannot set the pragma itself: the runtime's connection is already in its
  transaction when `env.py` runs. Default unchanged (on).

### Changed

- The SQLite migration engines say `PRAGMA foreign_keys=OFF` when enforcement
  is off instead of saying nothing, so a SQLite built with enforcement on by
  default (`SQLITE_DEFAULT_FOREIGN_KEYS=1`) does not keep it.

## 2.14.0 — 2026-11-28

A minor release: the preferences table without the HTTP side. No migration.

### Added

- `inator_backend_kit.preferences_models`: `UUIDv7UserPreferencesMixin`,
  `IntegerUserPreferencesMixin` and the choices their CHECK constraints allow
  (`DATE_FORMATS`, `CLOCKS`, `WEEK_STARTS`, `MAX_LOCALE_LENGTH`), loading no
  FastAPI. An application whose application layer imports its ORM models and
  must stay transport-free (an import-closure rule) builds `UserPreferences`
  on these; `inator_backend_kit.preferences` still exports the same names, so
  nothing else changes.

## 2.13.0 — 2026-11-27

A minor release: the Notifier can take a notification back. An alarm that
cleared leaves the devices its push reached and stays in the inbox marked
withdrawn. An application on the notification mixins must add one nullable
column before it bumps the pin (see Upgrading); the UI kit's NotificationList
(ui-kit#378) shows a withdrawn row.

### Added

- `Notifier.withdraw(session, *, user_id, tag, now=None)`, in the caller's
  transaction like `notify`: the user's notifications with that tag that
  stand get `withdrawn_at` and are marked read (the bell stops counting
  them); returns how many. Their push that was shown goes out again as
  `PushSender.withdraw`, at once (no quiet hours, no stale cut, no channel
  check); a push or ntfy message not sent yet is skipped (`withdrawn`) and
  never sent; a newer standing notification with the same tag whose push
  was shown keeps it, and one shown while the withdraw was on its way is
  shown again after it. A push in flight while it is withdrawn is still
  taken back. A withdraw refused to its last attempt is closed still
  `sent`, with the error.
- `NotificationOut.withdrawn_at` (`GET /notifications`).
- `NotificationEvent(..., push_ttl=, push_urgency=)`: each push of the event
  goes with that urgency and with what is left of that Web Push lifetime
  since the notification (the push sender's hour and `normal` without
  them); a push still queued (quiet hours, retries) once its `push_ttl` has
  passed is skipped as stale, and `push_ttl=0` is "now or never" (sent with
  a TTL of 0). "Coffee is ready" is worth 15 minutes, at `high`. Checked as
  the push sender checks them.

### Changed

- `prune` keeps the shown push row of a tagged notification that has not
  been withdrawn, past the 14 days of closed delivery rows, so an alarm
  standing for weeks can still be withdrawn from the devices; it goes with
  the notification (90/180 days, 500 per user).

### Changed (may fail a consumer's tests or start)

- `NotificationMixin` maps `withdrawn_at` (`DateTime(timezone=True)`,
  nullable). An application on the mixin that bumps to 2.13.0 without it
  fails the head-schema check at start and the inbox queries.
- `DeliveryWorker`'s `PushSending` protocol has `withdraw(user_id, tag)`
  (`PushSender` has it); a test double passed as `push` needs it only when a
  notification is withdrawn.

### Upgrading

Add the column in a migration in the same change that bumps the pin
(README "Notifications" has the `op.add_column` line). Existing rows stay
NULL: nothing was withdrawn before.

## 2.12.1 — 2026-11-27

A patch release for an application's cross-workspace probe. No migration.

### Fixed

- `workspace_testing.asgi_probe_client` hangs up as a browser does: once the
  whole body has come. It hung up before the route ran, so on 2.12.0 the
  probe of an application with search got no results from `GET /search`: the
  search took the hang-up for an aborted fetch and answered 409
  `search_cancelled` (a 500 where the application's session did not survive
  the cancel). It also cut a streamed download after its first chunk, so B's
  ids further in never reached the leak check. A stream that has not ended
  `stream_seconds` (default 2) after its answer started, such as server-sent
  events, is hung up on then.

## 2.12.0 — 2026-11-27

A minor release: `GET /search` stops working for a search nobody waits for.
Additive: no migration and no change for an application's providers.

### Changed

- `GET /search` stops a search nobody waits for. A client that hangs up (an
  aborted fetch) cancels its search at once: the provider being asked is
  cancelled (on PostgreSQL its statement is cancelled on the server and the
  connection discarded), and none after it is asked. A cancelled search
  answers 409 `search_cancelled`. Before, every keystroke's aborted request
  still ran every provider to its end, and a typist's requests queued on the
  connection pool: typing a name took seconds longer than pasting it.

### Added

- `GET /search?client=<id>`: the search box's own id (1..64 of
  `A-Za-z0-9_-`; ui-kit's `createApiSearchSource` sends one). A newer search
  by the same actor and `client` cancels the one still running, also behind
  a proxy that hides the hang-up. Without `client` a search never cancels
  another (a second tab, a script). Per process; see `docs/search.md`.
- `run_search(stopped=...)`: an async callable asked before each provider
  (the router passes whether its client hung up); once it answers `True`,
  `SearchCancelled` is raised. `SEARCH_CANCELLED`,
  `SEARCH_CANCELLED_RESPONSE` and `SearchCancelled` are exported.

## 2.11.1 — 2026-11-27

A patch release: a long single sign-on provider name no longer breaks
single sign-on for an application with `BrowserSessionSignInMixin`. No
migration and no API change.

### Fixed

- A `ProviderSettings` built in code (not read from `OIDC_BUTTON_LABEL`,
  which start-up already limits to 64 characters) with a longer `label`:
  the session's `auth_provider` keeps its first 64 characters. Before, on
  PostgreSQL, the insert overflowed `VARCHAR(64)` and every single sign-on
  failed.

## 2.11.0 — 2026-11-27

A minor release: each browser session says how it signed in (password or
single sign-on, with the provider's name). Additive: no migration is
required.

### Added

- How each browser session signed in, in `GET /auth/sessions`
  (`BrowserSessionOut.auth_method`: `password` or `sso`, and
  `auth_provider`: the single sign-on provider's name, its login button's
  `OIDC_BUTTON_LABEL`, e.g. "Authentik"; ui-kit shows it as a chip in
  Settings → Security → Sessions). It comes from `BrowserSessionSignInMixin`:
  two nullable columns, `auth_method VARCHAR(16)` and
  `auth_provider VARCHAR(64)`, recorded when the session starts (password
  login and registration, a bootstrap or invited one included: `password`;
  a single sign-on callback, auto-registration included: `sso`) and kept by
  every refresh. Optional, like `BrowserSessionClientMixin`: without it, and
  for a session that started before the migration, both are `null`. A
  method this kit does not know (written by a later kit) lists as `null`.

### Fixed

- A single sign-on session records its browser and address
  (`BrowserSessionClientMixin`) at the sign-in itself; before, it had none
  until its first refresh, so the sessions list showed it without a device
  for up to the access-token lifetime.

### Upgrading

- Nothing is required: the two fields appear in the OpenAPI as optional
  (regenerate a tracked copy). For the sign-in method add
  `BrowserSessionSignInMixin` to the session model with its add-only
  migration (README, "Secure browser sessions"); with exactly those column types
  autogenerate stays clean.

## 2.10.1 — 2026-11-27

A patch release: SQLite savepoints stay inside their session's transaction.
No migration and no API change.

### Fixed

- SQLite: a savepoint now stays inside its session's transaction. pysqlite
  begins a transaction only before an INSERT, UPDATE or DELETE, so a session
  that had only read when it opened `begin_nested()` sent SAVEPOINT with no
  transaction around it, and releasing the savepoint committed: its writes
  were visible to other connections at once and survived the session's
  rollback. The app engine (`create_async_session_bundle`) and the test
  engines (`sqlite_test_engine`, `sqlite_test_sync_engine`) now send `BEGIN`
  before such a savepoint. A savepoint that wrote keeps its locks until the
  session commits or rolls back, as on PostgreSQL; one that only read ends
  that transaction as it is released or rolled back, so it holds no SHARED
  lock afterwards, as before. Reads outside a savepoint still autocommit,
  and a connection in AUTOCOMMIT is left alone. PostgreSQL is unaffected.

## 2.10.0 — 2026-11-26

A minor release: the account's own browser sessions, listed and signed out
one by one or all but this one. Additive: no migration is required.

### Added

- The account's own browser sessions (Settings → Security → Sessions in
  ui-kit): `GET /auth/sessions` lists the signed-in user's live sessions
  (`BrowserSessionOut`: `current`, `created_at`, `last_active_at`,
  `expires_at`, `ip_address`, `user_agent` and the `browser` / `os` /
  `device` read from it); `DELETE /auth/sessions/{id}` signs one out at once
  (the calling one's id signs this browser out and expires its cookies);
  `POST /auth/sessions/revoke-others` signs out all but the calling one
  (`{ok, revoked}`). Mounted with every `BrowserSessionConfig`. Only the
  user's own sessions match (another account's id is 404
  `session_not_found`); an API token is 403
  `sessions_require_browser_session`; ending a session needs the trusted
  `Origin`.
- `BrowserSessionClientMixin`: two nullable columns, `user_agent` and
  `ip_address`, recorded at sign-in and at every refresh. Optional: an
  application adds it with a migration that only adds the columns; without
  it the list has the times and `null` device and address.
- `parse_user_agent` (`UserAgentInfo`): a User-Agent as browser, operating
  system and device kind, for the common browsers, without a dependency.

### Upgrading

- Nothing is required. The three routes appear in an application's OpenAPI
  (regenerate a tracked copy). For the device and address add
  `BrowserSessionClientMixin` to the session model with its add-only
  migration; sessions from before it show no device until their next
  refresh.

## 2.9.1 — 2026-11-26

A patch release: an application without the `photos` extra starts again, and
a database restored by pg_dump (or whose migrations re-added constraints from
their own definitions) passes the head-schema contract. No API change, no
migration.

### Fixed

- The head-schema contract accepts a CHECK or index made again from its own
  printed definition, as a pg_dump restore or a migration that re-adds
  constraints from `pg_get_constraintdef` makes it. PostgreSQL prints
  `kind IN ('personal', 'shared')` on a varchar column as
  `(kind)::text = ANY ((ARRAY[...])::text[])` and that text, added again, as
  `ANY (ARRAY[('personal'::character varying)::text, ...])`: the same
  constraint, which 1.14.0–2.9.0 refused at start-up and in the release gate
  ("check constraint ck_workspaces_kind differs from the runtime contract";
  healthinator's UUIDv7 migration re-adds every constraint that way). A
  definition that differs is compared once more with the expected one after
  the same round trip on the twin; real drift is still refused.
- An application without the `photos` extra (no Pillow) starts again:
  `admin` imported `avatars` at module level, so `create_auth_bundle` (and
  `inator_backend_kit.app` / `wiring`) raised `ModuleNotFoundError: No module
  named 'PIL'` since the admin list learnt avatars. The admin store imports
  `avatars` only when the application passes `avatar_model`. A test imports
  every module outside the extra (`photos`, `avatars`, `workspace_avatars`)
  with Pillow blocked. Found by healthinator's move to 2.x, which has no
  avatars.

### Docs

- `docs/application-architecture.md` «All or nothing: one set-based change»
  also covers picked `ids` that are one form edit confirmed after a dry run
  and undone as one change (Edit N things): same bound, same set-based shape,
  a picked row gone since the dry run refuses the whole request. A plan made
  again inside the lock reads past the session's identity map
  (`populate_existing`), child rows included.

## 2.9.0 — 2026-11-25

A minor release: a user's push devices. The test notification reaches the
browser it was asked from, not every device of the user, and the push routes
list the user's devices with a name, when each was added and last sent to,
a test each, rename and remove. An application on the push mixins must add
three nullable columns before it bumps the pin (see Upgrading); the UI kit
2.15.0 has the device list.

### Fixed

- `POST /push/test` takes the browser's `{"endpoint"}` and sends to that
  subscription alone, 404 `push_device_not_found` when it is not the caller's
  (nothing is sent). It sent the test to every device of the user, so "Send a
  test" on one phone rang all of them. Without a body (a UI kit before
  2.15.0) it still goes to every device.

### Added

- The device list (`inator_backend_kit.push`): `GET /push/devices`
  (`id`, `name`, `created_at`, `last_sent_at`, `endpoint_sha256`; never the
  endpoint or keys), `PATCH /push/devices/{id}` (`{"name"}`, 1–64
  characters on one line), `DELETE /push/devices/{id}` and
  `POST /push/devices/{id}/test`, each 404 `push_device_not_found` for a
  device that is not the caller's. Mounted for a `PushDeviceStore`; the
  reference `SqlAlchemyPushSubscriptionStore` is one.
- `POST /push/subscribe` takes `name` (what the browser calls itself, kept
  until the user renames the device) and `resume` (the page re-sending what
  it holds): a removed device's `resume` is refused once with 409
  `push_subscription_removed`, so it does not come back on its next visit;
  a subscribe without `resume` adds it again.
- `PushSender.send(..., endpoint=)` sends to one of the user's
  subscriptions; a sent `send` or `replace` records `last_sent_at` through
  the store's `mark_sent` (a failure there is logged, never raised).
- `PushDevice`, `PushDeviceStore`,
  `PUSH_DEVICE_NOT_FOUND`, `PUSH_SUBSCRIPTION_REMOVED`,
  `MAX_DEVICE_NAME_LENGTH`, `clean_device_name` and `endpoint_digest` are
  exported from `inator_backend_kit.push`.

### Changed (may fail a consumer's tests or start)

- `IntegerPushSubscriptionMixin` and `UUIDv7PushSubscriptionMixin` map three
  more columns, all nullable: `name` (`String(64)`), `last_sent_at` and
  `removed_at` (`DateTime(timezone=True)`). An application on the mixins
  that bumps to 2.9.0 without them fails the head-schema check at start, and
  the store's queries fail on the missing columns.

### Upgrading

Add the three columns in a migration (README "Web Push notifications" has the
`op.add_column` lines) in the same change that bumps the pin to 2.9.0. Nothing
is written to existing rows: their `name` stays NULL until the device's page
next re-sends its subscription with the UI kit 2.15.0.

### Docs

- `docs/application-architecture.md` «One action over many rows» gains
  «All or nothing: one set-based change»: an action the user confirms as one
  count may run in one transaction under the single command's lock when it is
  set-based (the set resolved and counted once, the rules checked over it
  before any write, one statement per kind of change, history rows in one
  multi-row INSERT, the lock hold measured at the bound, tests that keep its
  refusals and history rows the same as the single command's); a loop of the single
  commands inside one transaction stays ruled out (thinginator3000 #394:
  148 s at 5,000 rows as a loop, under 0.5 s set-based).

## 2.8.0 — 2026-11-25

A minor release: date and time preferences live on the account, so every
browser and everything the server writes for it (notifications, push, ntfy,
digests) use the same format, clock, first day of the week and zone.
Additive: nothing changes for an application that does not mount the route;
one that does adds a `user_preferences` table (its migration is in
`docs/preferences.md`) and needs `>=2.8.0`.

### Added

- `inator_backend_kit.preferences`: `UUIDv7UserPreferencesMixin` /
  `IntegerUserPreferencesMixin` (one row per account, none until the first
  change), `create_preferences_router` (`PATCH /auth/preferences`: any of
  `date_format` auto/named/dotted/iso, `clock` auto/24h/12h, `week_start`
  auto/mon/sun/sat, `time_zone` null or IANA, and the browser's
  `detected_time_zone` / `detected_locale` for Auto; answers all six; 422
  for anything else), `preferences_me_extra` (`preferences` in `/auth/me`),
  `load_preferences`, `DateTimePreferences` and `DateTimeFormatter` (`date`,
  `time`, `datetime`, `first_weekday`, `week_start`). Its OpenAPI models are
  `DateTimePreferencesIn` / `DateTimePreferencesOut`, so the notifications'
  `PreferencesIn` / `PreferencesOut` keep their names in the same document.
- `Notifier(..., preferences_model=)` and
  `notifications_for_installation(..., preferences_model=)`;
  `Notifier.notify(..., dates=)` writes the dates its `title` and `body`
  name (`{due:date}`, `{slot:time}`, `{slot:datetime}`, `{due:weekday}`) in
  the recipient's format and zone; `Notifier.formatter_for(session,
  user_id)` gives that formatter (the quiet hours' zone stands in for an
  account without one). `notify(..., texts=)` carries data, not template
  (a name or a note from the database) as a value named `{thing}`, never
  parsed, so a brace in it cannot fail the transaction or pick a format. Without `dates` or `texts` the
  text is stored as written.

## 2.7.0 — 2026-11-25

A minor release: a workspace gets a picture of its own, as an account has.
Additive: nothing changes for an application that does not mount the new
routes; one that does adds a `workspace_avatars` table (its migration is in
`docs/avatars.md`) and needs `>=2.7.0`.

### Added

- `inator_backend_kit.workspace_avatars` (the `photos` extra):
  `WorkspaceAvatarMixin`, `create_workspace_avatar_router`
  (`PUT`/`DELETE /workspaces/{id}/avatar`, `GET
  /workspaces/{id}/avatar/{version}`) and `workspace_avatar_urls`. Owners
  and editors change the picture, every member sees it, a viewer's change
  is `403 workspace_read_only`, a non-member's `404 workspace_not_found`;
  the upload rules and refusals are the account picture's.
- `WorkspaceOut.avatar` (`/auth/me` and `GET /workspaces`): the workspace's
  picture URL, null without one. Filled when the application passes
  `workspace_avatar_model=` to `create_workspace_dependency_bundle` (or
  `avatar_model=` to `WorkspaceConfig` / `make_workspace_me_extra`);
  without it the rows are unchanged.
- `SQLAvatars(..., key=)`: the column a picture belongs by
  (`user_id` by default).

### Fixed

- `PUT /auth/avatar`: the OpenAPI document lists its `429` (with
  `Retry-After`), which the upload limiter answers over 20 a minute.

## 2.6.0 — 2026-11-25

A minor release: Settings → Notifications can say that push and ntfy are
paused by quiet hours, and until when. Additive: the preferences answer
gains two fields; nothing an application calls changes. No schema change.

### Added

- `GET`/`PUT {prefix}/preferences`: `quiet_hours.active_until`, the UTC
  instant the quiet window push and ntfy now wait in ends (null outside
  one), and `quiet_hours.next_start`, when the next window begins (null
  without one). `active_until` is the end the deliveries are held until;
  `next_start` the first instant they are held at (a start the clock skips
  in a spring-forward gap begins at the jump).
- `next_quiet_start(now, zone, quiet_from, quiet_to)`
  (`inator_backend_kit.notifications`), beside `quiet_until`.
- `Notifier.clock`: the time `notify` (given no `now`) and the preferences
  view run at; default the current UTC time.

## 2.5.0 — 2026-11-24

A minor release: the notification wiring every application wrote by hand
moves into the kit. The VAPID key becomes installation state the kit keeps
(a file beside the keyring, made once), and one call each wires Web Push and
notifications from what the installation has. Additive: nothing changes for
an application that keeps its own wiring; one that uses the new names needs
`>=2.5.0`. No schema change.

### Added

- `ensure_vapid_key_file()` (`inator_backend_kit.push`): at the API's start,
  creates `web-push-vapid.key` (0600) beside `DATA_ENCRYPTION_KEYRING_FILE`
  unless it exists, or at `WEB_PUSH_VAPID_KEY_FILE`; never rewrites it.
- `vapid_config_for_installation()`: the installation's VAPID config.
  `WEB_PUSH_VAPID_PRIVATE_KEY` / `WEB_PUSH_VAPID_SUBJECT` win, then the key
  file; the subject defaults to `BROWSER_SESSION_PUBLIC_ORIGIN`. With no key
  provisioned the process signs with its own and logs a warning. Never
  prints or logs the private key.
- `vapid_key_path()`, `VAPID_KEY_FILE_ENV`, `VAPID_KEY_FILE_NAME`,
  `LOCAL_VAPID_SUBJECT`: where the key lives and the subject off https.
- `push_for_installation(sessions, subscription_model)` and
  `InstallationPush` (`vapid`, `store`, `sender`, `router(get_current_user,
  ...)`, `aclose()`).
- `python -m inator_backend_kit.push vapid-public-key`: the public key the
  routes serve, from the provisioned key (never the private one).
- `notifications_for_installation(events, tables, sessions, push=, ntfy=)`
  and `InstallationNotifications` (`notifier`, `delivery_worker`,
  `deliver()`, `prune()`, `periodic_jobs()`, `router(get_db,
  get_current_user)`, `aclose()`) (`inator_backend_kit.notifications`): the
  channels follow what is configured (inbox always, push with `push=`, ntfy
  unless `ntfy=False`).
- `ntfy_sender_from_env()`: `NtfySender` with `ntfy_policy_from_env()` whose
  links open `BROWSER_SESSION_PUBLIC_ORIGIN`.
- `DELIVERY_JOB`, `PRUNE_JOB`, `DEFAULT_DELIVERY_INTERVAL_SECONDS`,
  `DEFAULT_PRUNE_INTERVAL_SECONDS`: the periodic jobs' names and intervals.

### Upgrading (optional)

Replace the app's VAPID loading with `ensure_vapid_key_file()` in the
entrypoint and `push_for_installation(...)`. An application that kept its
key in `web-push-vapid.key` beside the keyring (Cookinator) keeps it: the
kit reads the same file, byte for byte. One that read only the environment
and had none set (push off) gets a key on its next start.

## 2.4.0 — 2026-11-24

A minor release: the admin's account rows carry each account's picture, so
the Users page shows the faces Members shows. Additive: an application
names its avatars table to get them; without it every row answers
`avatar: null`. No schema change.

### Added

- `/admin/users` rows carry `avatar`: `AdminUserOut.avatar`, the account's
  picture URL (`/api/avatars/<user id>/<version>`) when the application names
  its avatars table with `create_auth_bundle(avatar_model=UserAvatar)`
  (`AdminConfig.avatar_model`), null without a picture or without the
  table. The row a change answers (disable, enable, admin role) has it too.
  `avatar_prefix` (`/api`) is where the avatar routes are mounted. The
  avatar router's `can_view` has to admit admins for the URLs to load
  (`docs/avatars.md` step 5).
  Additive: an application that names no table answers `avatar: null`.

## 2.3.0 — 2026-11-24

A minor release: lockout protection for admins. It fixes two ways an admin
or an account could lock itself out and adds the names that come with it
(`OWN_PASSWORD_RESET`, `OWN_PASSWORD_RESET_REASON`,
`issue_password_reset(actor_id=)`), so an application that uses them needs
`>=2.3.0`. Nothing else changes for an application but the reset-code
route's new refusal; no schema change.

### Added

- `OWN_PASSWORD_RESET` (`inator_backend_kit.admin`): the code of the
  reset-code route's refusal for one's own account.
- `OWN_PASSWORD_RESET_REASON` (`inator_backend_kit.admin`): the own row's
  `reasons.reset_password`.
- `AdminService.issue_password_reset(user_id, actor_id=...)`: refuses a code
  for the actor's own account.

### Fixed

- An admin no longer gets a reset code for their own account: `POST
  /admin/users/{id}/password-reset` for oneself answers 409
  `own_password_reset` ("Change your own password under Account → Change
  password; a reset code is for someone else's account"), so a code that
  goes astray cannot lock its admin out. Codes for other accounts are
  issued as before. The own row says so ahead of the request:
  `can_reset_password: false` with `OWN_PASSWORD_RESET_REASON`.
  `AdminService.issue_password_reset(user_id, actor_id=...)` applies the
  rule when given the actor; without one (a CLI) it issues as before.
- Removing one's password and unlinking one's last identity at the same
  time (two tabs) no longer leaves the account with no way in: both lock
  the account's row first, so the second counts what the first left and is
  refused (409 `last_sign_in_method`).

### Notes

- Issuing a reset code never touched the current password or sessions; it
  still doesn't, now covered by a test.
- A code an admin issued for their own account before this release stays
  redeemable until it expires (24 hours) or a newer code replaces it: the
  row stores no issuer, so redemption cannot tell it apart.

## 2.2.0 — 2026-11-24

A minor release: a self-hoster opens ntfy to their LAN from the environment,
and the outbound-target policy judges NAT64 addresses by the IPv4 address
they carry. Additive; an application adopts the ntfy settings by building its
sender with `ntfy_policy_from_env()`.

### Added

- `ntfy_policy_from_env()` (`inator_backend_kit.notifications`) and
  `outbound_policy_from_env(prefix)`: an `OutboundTargetPolicy` from
  `NTFY_ALLOWED_NETWORKS` (accepted besides public addresses, http allowed to
  an IP address in them), `NTFY_BLOCKED_NETWORKS` (refused whatever else says)
  and `NTFY_NAT64_NETWORKS`. Unset or blank keeps public addresses only; a
  bad entry raises `RuntimeError` naming the variable at start-up. Loopback
  only when `127.0.0.0/8` or `::1` is listed; cloud metadata never.
- `OutboundTargetPolicy(nat64_networks=...)` and `DEFAULT_NAT64_NETWORKS`
  (`64:ff9b::/96`, `64:ff9b:1::/48`).
- `OutboundTargetPolicy.allowed_network_covers(address)`: whether an
  operator-named network, not public reachability or `allow_private`, lets
  the address in.
- `parse_networks` also splits on semicolons.

### Fixed

- A NAT64 address is judged by the IPv4 address its translator dials
  (RFC 6052), like an IPv4-mapped one. Python counts `64:ff9b::/96` reserved,
  so such addresses were refused by default but judged as nothing else: an
  operator who listed the prefix in `allowed_networks` for an IPv6-only host
  behind DNS64 let `64:ff9b::7f00:1` (loopback) and `64:ff9b::a9fe:a9fe`
  (cloud metadata) through, for ntfy, webhooks and proxies alike (the
  DNS64 bypass of Homebox GHSA-r9pf-rg22-655m). A NAT64 address of a public
  IPv4 server is now accepted like that server, and one of an allowed LAN
  address like that address.
  A NAT64 address also counts against an IPv6 `denied_networks` entry
  (denying the translator's prefix refuses all of it); an IPv4-mapped
  address is still judged by its IPv4 address alone.
- `transform_secret_rows` and `verify_keyring_sample` walk a table by its
  single-column primary key instead of a column named `id`, so the kit's own
  `notification_settings` (keyed by `user_id`) can have its `ntfy_token`
  encrypted in a migration and verified at start-up. A table without a
  single-column key is refused with `SecretStorageError`; tables keyed by
  `id` are walked as before.
- Loopback is opened only by an `allowed_networks` entry that is loopback
  itself (`127.0.0.0/8` or part of it, `::1`). A wide entry such as
  `0.0.0.0/0` that merely covers it used to open it; it no longer does. The
  README said loopback is refused always, which was not so either.
- The unspecified addresses (`0.0.0.0`, `::`), which a dial on Linux takes to
  the host itself, are refused inside any `allowed_networks` entry, like
  cloud metadata.
- `NtfySender` allows plain http only to an IP address an `allowed_networks`
  entry names (`OutboundTargetPolicy.allowed_network_covers`, new). A private
  address let in by `allow_private=True` alone used to be accepted over http
  as well, sending the token in the clear; it now needs https.

## 2.1.1 — 2026-11-23

### Fixed

- `NotificationPreferenceMixin` keys `notification_preferences` by
  `(user_id, event, channel)`, in that order; 2.1.0 keyed it
  `(event, channel, user_id)`. A migration written as the README shows was
  refused by the head-schema check ("primary key differs from the runtime
  contract"), and one user's choices were not one range of the key. An
  application that already created the table under 2.1.0 must drop and
  re-create its primary key as `(user_id, event, channel)` in a migration
  before the 2.1.1 head-schema check accepts it.

## 2.1.0 — 2026-11-23

A minor release with two new feature modules, both additive: account
avatars (`inator_backend_kit.avatars`, the `photos` extra) and
notifications (`inator_backend_kit.notifications`; ntfy needs the new
`ntfy` extra), with ntfy per user (each user's own topic URL and token, no
deployment setting). An application that adopts either adds its tables
(`user_avatars`; the four notification tables). Pair them with
`@inator/ui-kit` 2.1.0. Both are provisional until Thinginator3000 runs them.

### Added

- `inator_backend_kit.avatars` (needs the `photos` extra): one square
  picture per account. `UUIDv7UserAvatarMixin` / `IntegerUserAvatarMixin`
  (table `user_avatars`: `user_id` primary key cascading with the account,
  `image` bytea, `sha256`, `updated_at`, a 256 KiB check), and
  `create_avatar_router(AvatarRouterConfig(...))`: `PUT /auth/avatar`
  (multipart `file` + `crop_x/y/w/h`, up to 10 MiB, 20 a minute),
  `DELETE /auth/avatar`, `GET /avatars/{user id}/{version}` (immutable,
  behind `can_view`). The upload is decoded by `PhotoDecoder`, cut square on
  the upright image and re-encoded as a 256 px WebP without metadata; its own
  bytes are never kept. `avatar_me_extra(model, inner)` adds `avatar` to
  `/auth/me`; `avatar_urls(db, model, ids)` gives a members list its URLs.
  `AvatarService` / `SQLAvatars`: the routes' commands, each in its own unit
  of work over a repository that never commits; a new picture is one upsert,
  so two first uploads at once leave one row. Provisional until
  Thinginator3000 runs it (`docs/avatars.md`).
  **Migration**: an application that adopts it adds the table.
- `PhotoDecoder.portrait(..., fit=)`: the crop is adjusted once the upright
  size is known, inside the decode budget.

- `LeaseQueue(exhausted_values=)`: what to write with a row closed because
  its last attempt's lease ran out (a status, a finish time).

- `inator_backend_kit.notifications` (ntfy needs the new `ntfy` extra): an in-app inbox behind
  the bell, per-user preferences per event type × channel (`inbox`, `push`, `ntfy`),
  quiet hours on the user's zone, and an outbox delivered by `DeliveryWorker`
  on `LeaseQueue` (retries with backoff, `SKIP LOCKED`, a day-late push
  skipped). `Notifier.notify` runs in the producer's transaction and stores a
  `dedupe_key` once per user. Four model mixins (the application owns the
  tables and the migration), `create_notifications_router` (list, unread
  count, read/unread, read-all up to a row, preferences) and a retention
  `prune`. `Notifier.forget(user, workspace)` deletes what a former member
  was told about a workspace. The routes' commands own their unit of work;
  refusals are `NotificationError` codes (`NOTIFICATION_ERROR_CATALOG`),
  rendered by the routes. Provisional until Thinginator3000 runs it.
  **Migration**: an application that adopts it adds the four tables.
- ntfy channel, per user: each user sets their own topic URL
  (`https://ntfy.sh/<topic>` or their own server) and an optional access
  token in the preferences (`ntfy: {url, token}`; answered as
  `{url, token_set}`, the token never). No deployment setting; no topic URL,
  no ntfy for that user. `NtfySender(policy=, public_origin=)` checks each
  URL with `OutboundTargetPolicy` on save and before each publish, dials the
  address it judged, and refuses private, loopback, link-local and metadata
  targets unless the policy opens them; plain http only for such an opened
  address. 429/5xx/unreachable retried, other refusals and redirects
  `failed`; stored reasons name no topic or token. A token is not carried to
  another server. `POST /notifications/ntfy/test` sends a test to the saved
  topic. `NotificationSettingsMixin` gains `ntfy_url` and `ntfy_token`
  (`__ntfy_token_type__` for `EncryptedText`).

## 2.0.0 — 2026-11-23

A major release: the invite lifetime is `INVITE_TTL_DAYS` and nothing
else. No compatibility layer; an application upgrades its code and its UI
kit (`@inator/ui-kit` 2.0.0) together with this release. Nothing else is
removed: the deprecations announced for "2.0" (`fastapi_contracts`'
inventory and snapshot, `workspace_twin_testing`, `create_auth_router`
without `browser_session`, `token_requires_password` and the ignored
`currentPassword` of `POST /tokens`) keep working, still warn, and now go
in 3.0; so does the planned `__Host-` cookie rename.

### Upgrading from 1.x

1. Drop `invite_default_expires_in=` and `invite_max_expires_in=` from
   `create_auth_bundle(...)` (and `default_expires_in` / `max_expires_in`
   from an `InvitesConfig`, `invite_default_expires_in` /
   `invite_max_expires_in` / `invite_has_expiry` from an `AdminConfig`).
   Left in, they are a `TypeError` at import.
2. Set `INVITE_TTL_DAYS` in the environment if 7 days is not the lifetime
   you want (a whole number, at least 1). The value an admin picked in
   Settings (`invites.default_expires_in`) is no longer read: an instance
   that relied on it gets 7 days until `INVITE_TTL_DAYS` is set.
3. An invite model without `expires_at` (never-expiring invites) is
   refused when the router is built: add the column.
4. Upgrade `@inator/ui-kit` to 2.0.0 in the same PR: a 1.x kit sends
   `expiresIn`, now an unknown field (422), and reads the removed settings
   fields. Regenerate a typed client from OpenAPI: the fields below are
   gone from `AdminSettingsOut`, `AdminSettingsPatch`, `InviteSettingsOut`
   and the invite create body.
5. Invites created before the upgrade keep their stored `expires_at`.
6. Not affected: the deprecated bootstrap invite of an application without
   `bootstrap=` (`ensure_first_invite(expires_in=)`,
   `setup_inator_app(bootstrap_invite_expires_in=)`). It keeps its own
   lifetime, 7 days by default and `"never"` allowed, until that seed goes;
   it is the one invite `INVITE_TTL_DAYS` does not decide.

### Removed (breaking)

- The per-request lifetime: `POST /invites` takes only `note`; `expiresIn`
  (or `expires_in`) is an unknown field, 422. The 400 `Invalid expires_in`
  / `Invites can last at most …` answers are gone from the route.
- The admin setting: `AdminSettingsOut.invite_default_expires_in` and
  `invite_max_expires_in`, `AdminSettingsPatch.invite_default_expires_in`
  (now 422) and `InstanceSettings.invite_default_expires_in`; the
  `invites.default_expires_in` key is neither read nor written.
- `InviteSettingsOut.default_expires_in` and `max_expires_in`:
  `GET /invites/settings` answers `{can_create}`.
- `create_auth_bundle(invite_default_expires_in=, invite_max_expires_in=)`,
  `InvitesConfig.default_expires_in` / `max_expires_in`,
  `AdminConfig.invite_default_expires_in` / `invite_max_expires_in` /
  `invite_has_expiry`, and the never-expiring mode for an invite model
  without `expires_at`: the router now refuses such a model. An
  application that passes one of the removed arguments (thinginator:
  `invite_default_expires_in="30d"`) fails at import until it drops it and
  sets `INVITE_TTL_DAYS`.

### Added

- `INVITE_TTL_DAYS` (a whole number, at least 1, no upper limit; 7 when
  unset): every new invite's lifetime, read when the routers are built; 0,
  a negative number or anything that is not a whole number stops the
  application: `INVITE_TTL_DAYS must be at least 1, got 0`,
  `INVITE_TTL_DAYS must be an integer, got 'abc'`. (A lifetime past year
  9999, which no datetime holds, is refused the same way.)

### Follow-up

- A data migration deleting the `kit_settings` rows with key
  `invites.default_expires_in` (a key/value row, not a column; no schema
  change). Not written yet.

## 1.18.0 — 2026-11-22

A minor release: global search for the ui-kit shell's "/" dialog, in the new
`inator_backend_kit.search` module. Nothing changes for an application that
does not mount the router. No table, no migration; no API removed or renamed.

### Added

- `inator_backend_kit.search`: global search for the shell's "/" dialog.
  An application registers providers (`SearchProvider`: key, label,
  optional roles, `search(request, context=, db=)`) in a `SearchRegistry`
  and mounts `create_search_router(SearchConfig(registry, context=, db=))`
  as `GET /search?q=&limit=&providers=`. Groups keep the registry's order;
  each provider runs in its own savepoint, so one that fails answers
  `error: "unavailable"` and the rest still answer (on PostgreSQL too);
  providers not yet asked when the 2 s budget is spent answer `timeout`
  (no deadline: the app's `statement_timeout` bounds a slow one). A provider limited to
  some roles is left out for the others. Hit and "see all" URLs must be
  paths of the app (`app_path_problem`). Rate limit per actor, 120 a
  minute by default. `title_score` ranks whole, start, word start and
  substring matches. An API token needs the `all` scope (or one of
  `SearchConfig.token_scopes`); titles, subtitles and notices are cut at
  200 characters. A provider answers `None` when its group has no place
  for the text: the answer then has no group for it. No table, no
  migration.
- `inator_backend_kit.search_testing.search_isolation_problems`: run the
  registry as two workspaces seeded with the same records and list every
  hit, total or failure that crosses them. See docs/search.md.

## 1.17.0 — 2026-11-22

A minor release: single sign-on with an OpenID Connect provider, in the new
`oidc` extra. Nothing changes for an application that does not pass `oidc=`;
one that does adds the `oidc_identities` table. No API is removed or renamed.

### Added

- Single sign-on with any OpenID Connect provider (`inator_backend_kit.oidc`,
  the new `oidc` extra): `create_auth_bundle(oidc=oidc_config_from_env(OidcIdentity))`
  adds `/auth/sign-in-options`, `/auth/oidc/<slug>/start|callback|link`,
  `/auth/sign-in-methods`, `/auth/identities/<id>/unlink`,
  `/auth/password/remove`, and the read-only `/admin/sso` with its Test.
  Configured from the environment only (`OIDC_ISSUER`, `OIDC_CLIENT_ID`,
  `OIDC_CLIENT_SECRET`, `OIDC_BUTTON_LABEL`, `OIDC_ENABLED`,
  `OIDC_AUTO_REGISTER`, `PASSWORD_LOGIN`, `PASSWORD_LOGIN_BREAK_GLASS`).
  Asymmetric ID-token signatures only. Accounts made on first sign-in get a
  username from `preferred_username` in Ukraine's national transliteration.
  An application that uses it adds one table, `oidc_identities`; nothing else
  changes for applications that do not. Provisional until Thinginator3000
  runs on it. See `docs/oidc.md`.

## 1.16.1 — 2026-11-20

A patch release: one fix to the request-body limits under the kit's test
client, and a test for a promise of 1.16.0's logout. No API change, no
migration.

### Fixed

- With `total_timeout_seconds` set, a handler that works past the bound
  before reading a body the server already holds answered 408 under
  `asgi_client` (httpx's ASGI transport sends the body and then an empty
  end message) but 200 under uvicorn (one message). The empty end of the
  body is now read without waiting too; further bytes are still refused.
  An app's tests now see the answer production gives.

### Tests

- `POST /auth/logout` and `POST /auth/revoke-all` with two family-hint
  cookies (own and tossed, either order) revoke both families; revoking
  only the first hint passed the suite before.

## 1.16.0 — 2026-11-20

A minor release of the decisions taken on the third round's proposals:
a refresh with two refresh cookies is refused, a migration
statement no longer waits five minutes for a table lock, an unset token
lifetime is the default, `bounded_json` refuses text no database stores,
and the workspace-table check accepts the kit's own default-workspace
pointer. No migration.

### Added

- `bounded_json(..., storable=False)`, for an endpoint that keeps such a
  value and stores it through `replace_unstorable_json`.
- `inator_backend_kit.migrations.DEFAULT_STATEMENT_LOCK_TIMEOUT_SECONDS`
  (10).
- `inator_backend_kit.auth.REFRESH_COOKIE_AMBIGUOUS`
  (`"refresh_cookie_ambiguous"`).

### Changed (may fail a consumer's tests or deploy)

- **Deploys behind a long transaction now fail fast and need a retry.**
  Once the advisory lock is held, each migration statement waits at most
  `MIGRATION_STATEMENT_LOCK_TIMEOUT_SECONDS` (`statement_lock_timeout_seconds=`)
  for a table lock, now 10 s by default instead of the advisory lock's 300 s.
  A migration whose `ALTER TABLE` waits behind a report, a backup or a
  forgotten `psql` session fails with SQLSTATE 55P03, is rolled back, and
  the deploy restores the previous release; retry it once that transaction
  has ended. A second migrator still waits the full advisory-lock time.
  `MIGRATION_STATEMENT_LOCK_TIMEOUT_SECONDS=off` (`None`) restores the
  previous behaviour.
- `bounded_json` refuses a NUL or a lone surrogate in any string or key of
  the value (422, `text_unstorable`, with the field's `loc`). PostgreSQL's
  `jsonb` refused it as a 500 before.
- `POST /tokens` with `"expiresIn": ""` or `null` mints a token with the
  90-day default, as an omitted lifetime and an invite do. Only `"never"`
  mints a token that never expires.
- `find_unscoped_workspace_tables` reports a `users` declaration whose only
  workspace reference is the kit's `default_workspace_id` as stale.

### Fixed

- `POST /auth/refresh` answers 401 `refresh_cookie_ambiguous` when the
  `Cookie` header carries the refresh cookie's name more than once, instead
  of using the last one: a cookie set for the parent domain by another host
  (cookie tossing) could otherwise sign the victim in to the attacker's
  account. The answer clears no cookie, because a host-only clear would
  leave the tossed one for the next refresh; every refresh is refused until
  the user clears the site's cookies. Neither session family is rotated.
  `POST /auth/logout` and `POST /auth/revoke-all` revoke the family of every
  refresh cookie and family hint the header carries (logout revoked only the
  last, revoke-all only the user's own), so the tossed cookie their host-only
  clear leaves behind cannot refresh either. The cookie keeps its name.
  Not closed: a browser with no refresh cookie of its own (signed out) that
  carries a single tossed one is still refreshed into that session; the
  `__Host-` rename in 2.0 closes it. Until then no untrusted host may share
  the parent domain.
- `find_unscoped_workspace_tables` no longer reports
  `users.default_workspace_id` on a model built on `AuthUserMixin` /
  `UUIDv7AuthUserMixin`; another workspace reference on that table, or the
  same column name on another table, is still reported.

### Upgrading

Bump the pin and run the suite. Drop a `users` entry that only covered
`default_workspace_id` from the isolation test's global tables. Expect a
deploy that migrates behind a long transaction to fail and need a retry, or
set `MIGRATION_STATEMENT_LOCK_TIMEOUT_SECONDS=off`. An endpoint that stores
arbitrary JSON with NUL characters passes `storable=False` and cleans the
value with `replace_unstorable_json`. A client that sends an empty token
lifetime to mean "never" sends `"never"`.

## 1.15.0 — 2026-11-20

A minor release of the third round of fixes from the 2026-11-19 review:
a short bootstrap code, a dripped request body and several
spellings of one id no longer get through, and the architecture and test
helpers report what they used to call clean. No migration.

### Added

- `RequestBodyLimits.min_bytes_per_second` (default 4096) and
  `RequestBodyLimits.body_read_seconds(size)`.
- `inator_backend_kit.bootstrap.BOOTSTRAP_CODE_MIN_LENGTH` (16).
- `SweepReport.complete` and `--fail-on-not-swept` on
  `python -m inator_backend_kit.workspace_filter_sweep`.

### Changed (may fail a consumer's tests or start)

- An install without users refuses to start with `BootstrapCodeInvalid`
  when `BOOTSTRAP_CODE` is shorter than 16 characters, and such a code
  matches no registration. An instance that has users only warns, as before.
- Body admission bounds the body's rate: from the handler's first read, a
  body must arrive within the idle timeout plus its declared length (else
  the route's cap) at `min_bytes_per_second`, or the request is a 408. A
  1 MiB route gets 286 s. `total_timeout_seconds` stays a fixed bound on top.
- `parse_entity_id` reads one spelling per id: ASCII digits with an
  optional minus sign for an integer (no `+`, padding or other scripts'
  digits; leading zeros stay accepted), the hyphenated 36-character form
  for a UUID (no braces, URN, bare hex or padding). Other spellings are
  invalid ids.
- `OutboundTargetPolicy` refuses `fec0::/10` unless `allowed_networks`
  opens it, lists `192.0.0.192` in `METADATA_ADDRESSES`, and refuses a host
  with a percent sign before resolving it.
- `SupervisedWorkers.start()` raises `RuntimeError` while a worker that a
  timed-out `stop()` gave up on is still running.
- `POST /tokens` refuses a blank name (422 on `name`).
- `validate_http_url` refuses a lone surrogate (`text_unstorable`).
- `decode_or_422` answers the fixed `CURSOR_ERROR_MESSAGE` instead of the
  refused cursor's namespace and sort.
- `find_unscoped_workspace_tables` reports a table without `workspace_id`
  that has any foreign key to the workspace table, unless it is declared
  global with a reason.
- `find_port_type_violations` also looks one level down and deeper: the
  fields of the Pydantic models, dataclasses, TypedDicts and NamedTuples a
  port names, the type a `NewType` stands for, a result typed by a type
  variable nothing binds, and ports written as abstract base classes.
- `find_transaction_boundary_violations` reports an allow-list entry that
  matches no file or function as `transaction-allowlist-stale`.

### Fixed

- A route registered after `setup_inator_app` answers instead of the SPA's
  `index.html`.
- An asyncpg-only URL option (`ssl`, `timeout`, statement-cache settings,
  `command_timeout`) no longer breaks every migration; an `ssl` or `timeout`
  value libpq cannot take is refused by name.
- `local_month_utc_bounds` / `local_year_utc_bounds` / `local_day_utc_bounds`
  raise `ValueError`, not `OverflowError`, for year 1 east of UTC.
- The `IanaTimezoneName` 422 no longer repeats the submitted value.
- `portrait()` refuses a non-JPEG past the pixel budget before reading its
  EXIF (which decodes a PNG), and refuses a crop with a non-finite side.
- An upload cancelled mid-write leaves no files behind.
- Disabling an account (or a password reset by code) leaves the account's
  "last seen" where it was.
- `postgres_migrated_database` puts each trigger back as the migrations
  left it, and reloads seeded tables that reference each other.
- `workspace_filter_sweep` reports `in`/`not in`, chained comparisons,
  `table.c["workspace_id"]` and `.get(Model, {"workspace_id": ...})` as not
  swept.
- The route-adapter rule accepts `page = await queries.list(...)` followed
  by `return page`.
- The stateless refresh mode, `fastapi_contracts` and
  `workspace_twin_testing` announce their removal for 2.0 instead of 0.26.0.

### Upgrading

Bump the pin and run the suite: what fails now was a real gap. Give a
fresh install a `BOOTSTRAP_CODE` of 16 characters or more. A route that
reads its body slowly per chunk raises its cap or passes
`min_bytes_per_second=None`. Fix a port the typed-ports rule now reports
(a DTO field typed `Any`), add `workspace_id` to a table that reaches a
workspace under another column name or declare it global with a reason,
and delete allow-list entries reported stale. Clients that build URLs from
the ids the API returns are not affected by the stricter id parsing.

## 1.14.0 — 2026-11-20

A minor release of the second round of fixes from the 2026-11-19 review:
test and release-gate helpers that called a broken
application clean now fail it, and several 500s are the answers they should
be. No migration: the kit's timestamp defaults compile to the same
PostgreSQL DDL as before.

### Added

- `inator_backend_kit.request_parameters.find_dropped_parameter_metadata(app)`.
- `inator_backend_kit.equipment.EquipmentError`, the common base of the equipment refusals.
- `make_workspace_bulk_statement_guard` (installed by
  `install_workspace_audit_guard`).
- `inator_backend_kit.models.timestamp_now()`, the kit's timestamp default.
- `int_bits=` on the cursor codec: 32 for an `Integer` keyset column,
  `None` for a key compared with a `Numeric` expression that may pass int64.

### Changed (may fail a consumer's tests or start)

- `setup_inator_app` raises `RuntimeError` naming every route or dependency
  parameter spelled `x: Annotated[T, <validation>] = Query()` (or `Path()`,
  `Body()`, ...), a pydantic `Field(max_length=...)` included: FastAPI drops
  that validation. Put the marker inside the `Annotated`.
- `run_cross_workspace_probes().assert_clean()` fails on any unprobed route
  (exclude it with a reason), treats `*_ids` and `ids` body fields as id
  fields, and requires every foreign id it sends to be one workspace B can
  actually see, as a whole value in B's answers or read URLs.
- The architecture rules (import boundaries, route adapters, transaction
  boundaries, ports, cycles) raise `ValueError` for a root that does not
  exist or holds nothing to read, instead of passing.
- `MetadataSchemaContract` refuses partial/full index drift, another index
  predicate or expression, a server default differing in case, another
  CHECK and another foreign-key ON UPDATE. A SERIAL integer key now passes.
- The release-gate schema signature covers trigger enablement, index
  validity, RLS and policies, privileges, domains, partitions, persistence,
  materialized view queries and every non-system schema.
- Bulk `INSERT ... SELECT` gets the statement scope, and in a session the
  guard scopes its workspace column must be an ORM workspace column of a
  `WorkspaceOwnedMixin` model it selects (`WorkspaceAuditConfig.owned_mixin`
  for another marker, which the statement scope given that config filters
  too; a scope `owned_mixin=` naming any other marker than the config's,
  `WorkspaceOwnedMixin` by default, refuses to install)
  or the session's workspace (`literal(B)`, and a subquery's, a
  CTE's, a union's or a Core table's column, are refused); a bulk `UPDATE`
  that sets the workspace column is refused in every session (in a bulk
  UPDATE by primary key without WHERE, the key columns find the row and are
  not values), and in a bound session a bulk UPDATE by primary key that
  names another workspace's row is refused. `include_all_workspaces=True` on
  the statement allows a deliberate cross-workspace one.
- The cursor codec refuses an int key past `int_bits` (int64 by default)
  in `decode` (a 400) and in `encode` (a `ValueError` naming
  `int_bits=None`).

### Fixed

- A workspace-owned API-token model under the statement scope: `X-API-Token`
  requests, the admin's user list and disabling an account no longer answer
  500 (fail-closed scope), and a token of another workspace is no longer
  "invalid" in a bound session; disabling deletes the account's tokens in
  every workspace.
- An integer id past its column's width (int2/int4/int8) is an unknown id
  (the routes' 404), not a driver 500.
- A blank nullable profile field (`email: ""`) in registration and
  `PATCH /auth/me` is stored as null, so it takes no unique slot.
- A tampered unsigned cursor whose value no database can bind is a 400.
- Equipment refusals answer their status without `EQUIPMENT_ERROR_CATALOG`
  merged into the application's catalog.
- The fail-closed 500 of an uncatalogued `ApplicationError` and a raising
  readiness check (503) are logged with the reason.
- Keyset pages over `created_at` on SQLite list every row once, on tables
  created from the metadata (below for migrated ones).
- A failed migration revision on SQLite leaves nothing behind.

### Upgrading

Bump the pin and run the suite: what fails now was a real gap. Fix a
dropped-validation parameter by moving the marker into the `Annotated`;
exclude a route the probe runner cannot probe with a reason, or give it a
probe; fix schema drift the contract now reports in a migration. Apps may
drop their own `email || undefined` around the sign-up form.

An `insert().from_select()` that selects a Core table's columns
(`Model.__table__.columns`) selects the ORM attributes instead, which the
statement scope filters. This is a fix, not a contract break: a Core column
is never scoped, so the same statement without its own WHERE copied another
workspace's rows. The one fleet caller is thinginator's
`duplicate_thing` (`backend/app/application/things/duplicate.py`), whose
`_copy_rows` selects a filtered list of table columns: select
`*(getattr(model, c.key) for c in columns)` instead of `*columns`. The guard
refuses the statement before it runs, so without the change every duplicate
is a 500, whether or not the thing has rows to copy.

A listing whose int cursor key is a `Numeric` expression that can pass
int64 (a total in cents) passes `int_bits=None` and bounds the value itself;
otherwise `encode` raises once a value passes int64. A SQLite database made
by migrations keeps `DEFAULT CURRENT_TIMESTAMP` on its timestamp columns
(`sa.func.now()` in a revision), which the schema contract accepts and
which still lists rows of one second wrongly: a revision that moves the
default to `timestamp_now()` fixes it. PostgreSQL is not affected.

## 1.13.0 — 2026-11-19

A minor release of fixes from the 2026-11-19 review of the kit:
equipment settings no longer come back masked and saved as the mask, a
damaged photo is a refusal instead of a 500, a disabled or signed-out
account's devices and invites stop working, and the reconcile tool will not
empty a store a wrong database knows nothing of. No migration: no stored
row changes shape. Applications that mount equipment (cookinator,
fitnessinator) should take it for the equipment fix.

### Added

- `create_auth_bundle(push_subscription_model=...)` (also
  `AuthConfig.push_subscription_model`, `AdminConfig.push_subscription_model`):
  disabling an account, `POST /auth/revoke-all` and `POST
  /auth/password-reset` forget the account's Web Push subscriptions in their
  own transaction. A password change and a plain sign-out keep them. Without
  the option nothing changes.
- `AdminConfig.invite_model` (passed by `create_auth_bundle`).
- `reconcile_cli --database-names-no-file` (below).

### Fixed

- Equipment: saving the edit form no longer stores the mask. A device whose
  user name equals its password (or whose host contains it) is answered
  with `••••••` in that setting, as before; an update (and a draft test of
  saved equipment) now gives every setting sent back exactly as answered its
  stored value, and a secret sent back as `••••••` keeps the stored secret,
  like a blank one.
- Equipment: secrets are masked field by field, in the settings and in what
  a provider or the runtime wrote (status, detail, metrics, facts, event
  kind, summary, data, raw bytes, test messages and details, keys inside
  those included), never in the answer's own keys, ids, times, enum
  literals or the equipment's name. A secret spelling `unknown` made
  `POST /equipment` answer 500 after committing and every later list 500;
  `event` broke the diagnostics; a two-digit PIN masked event ids, and a
  client resuming after one got the whole feed again.
- `PhotoDecoder`: a damaged EXIF block (orientation other than 1) or a
  damaged AVIF is `refuse()`, not a `TypeError`/`struct.error`/
  `RuntimeError` out of `decode`/`portrait`/`open` (a 500). `decode` turns
  the image upright from the orientation alone, so a photo with damaged
  EXIF but sound pixels is taken. A refusal made of one of those exception
  types logs a warning with the type name (`inator_backend_kit.photos`).
- `POST /auth/password-reset` deletes the account's API tokens when
  `token_revoked_on_password_change=True`, as `POST /auth/password` does.
- Disabling an account revokes the invites it made that registered nobody
  yet; so does taking the admin role while only admins may invite. Before,
  a disabled account's own code could register a new account.
- `reconcile_cli --delete` against rows that name no file while the store
  holds unreferenced files deletes nothing and exits 2 (a database not
  restored yet, or the wrong `DATABASE_URL`, emptied the store and said "in
  agreement"). `--database-names-no-file` says the empty database is right.

### Not changed

- Sign-in is still throttled per client address only; a per-account
  failure budget is left for a decision (any default lets a stranger lock
  the owner out for the window).

## 1.12.0 — 2026-11-15

A minor release for a settings round: new personal
workspaces are named after their owner, only admins create invites unless an
admin chose otherwise, the invite list says when an invite was revoked, a
new API token has a real request to try, and minting one no longer asks for
the password. The browser half is
`@inator/ui-kit` 1.68.0. No migration: no stored row changes.

### Added

- `GET /tokens/whoami` (`create_auth_bundle`; `TokensConfig.get_token_user`):
  answered by an `X-API-Token` alone (or a signed-in session), it says the
  account (`username`), `via` (`api_token` | `jwt`) and, for a token, its
  `token_name`, `token_expires_at` and `workspace_id`. The ui-kit's token
  quick start shows `curl -H "X-API-Token: …" <origin>/api/tokens/whoami`
  instead of an example URL that did not exist.
- The invite list (`GET /invites`, `InviteOut`, `HashedInviteOut`) carries
  `revoked_at`, so a revoked invite (and an expired one deleted afterwards)
  is told from an expired one. An application's own `response_model` without
  the field is answered as before.
- `default_personal_workspace_name(user)`: "<display name or username>'s
  workspace", cut to the 128 characters of the name column.
- docs/application-architecture.md, "One action over many rows": a bulk route
  is N single commands, each in its own unit of work, each item's result
  answered with counts.

### Changed

- `make_personal_workspace_provisioner` names a new personal workspace
  `default_personal_workspace_name(user)` instead of "Personal" for everybody
  (a switcher shared with others could not tell them apart). `name_fn` still
  replaces it; an existing workspace keeps its name (no rename, no migration).
- `invites.creators` defaults to `admins`: on an instance whose admin never
  chose, only admins create invites. A stored `all` is kept; an application
  without a settings table (no `setting_model`, nobody can choose) still lets
  every user create them.
- `POST /tokens` no longer asks for the current password (an account
  that signs in through OIDC has none). Nothing breaks on upgrade:
  `create_auth_bundle(token_requires_password=...)` (default now `False`) and
  `TokensConfig.require_current_password`, `password_work_limiter`,
  `password_attempt_limiter` are accepted and ignored, and a `currentPassword`
  in the body (`@inator/ui-kit` ≤ 1.67 with `requireCurrentPassword`) is
  ignored. The route's 400 `current_password_invalid`, 429
  `token_create_rate_limited` and 401 responses leave its OpenAPI document,
  and minting no longer spends the login budget. Drop the options when you
  next touch the app; they are removed in 2.0. The browser half is
  `@inator/ui-kit` 1.68.0 (#254), whose token dialog asks for no password;
  with an older ui-kit set `:require-current-password="false"` instead of
  dropping the prop (its `SettingsTokensPage` defaults it to `true`).
  `POST /auth/password` still needs the current password.

## 1.11.0 — 2026-11-15

A minor release: the admin API says on each account row what the admin may
do to it, and an admin cannot take their own admin role. `admin` is still
provisional (kit-first, Thinginator its first application); Thinginator
drops its own copy of both in the same round. The browser half is
`@inator/ui-kit` 1.64's `SettingsUsersPage`, which reads the flags.

### Added

- The account routes (`GET /admin/users`, `POST …/disable`, `POST …/enable`,
  `PATCH /admin/users/{id}`) answer `AdminUserRowOut`: the account with
  `can_disable`, `can_delete`, `can_change_admin`, `can_reset_password` and
  `reasons` (`AdminUserReasonsOut`), from the kit's own rules: one's own
  account, the last enabled admin, no `delete_user_fn`, a disabled
  account's reset code. Fields are added, none removed.
- `create_auth_bundle(admin_user_row_fn=...)` (`AdminConfig.user_row_fn`):
  `(row, admin_id) -> row`, the application's word on each row after the
  kit's (needs `setting_model`, which builds the admin router). Only its
  `reasons` count: the kit's refusals stay, the flags follow the reasons.
  `AdminService` builds every row before its command commits, so a failing
  hook rolls the command back. `AdminService.list_users`, `disable_user`,
  `enable_user` and `update_user` take `actor_id` and answer
  `AdminUserRowOut` (an `AdminUserOut` with the flags).
- `admin_user_row`, `admin_user_rows` and the reason texts
  (`OWN_ACCOUNT_REASON`, `LAST_ADMIN_REASON`, `NO_DELETION_REASON`,
  `DISABLED_REASON`) for an application's own route.

### Changed

- `PATCH /admin/users/{id} {"is_admin": false}` on one's own account
  answers 409 `own_account` ("You cannot remove your own admin role;
  another admin can"), whether or not another admin exists; the only
  admin's own request said `last_admin` before. `AdminService.update_user`
  takes `actor_id` for it (the routes pass it; a caller without it, a CLI,
  keeps only the last-admin rule).

### Upgrading

- An application that replaced the kit's account routes to add these flags
  (Thinginator) can drop them and pass its own wording through
  `admin_user_row_fn`.

## 1.10.1 — 2026-11-13

Documentation only: `admin`'s browser half is `@inator/ui-kit` **1.58.0**.
docs/application-architecture.md and the `admin` module's docstring now
say so. The 1.10.0 notes below stay as shipped and still name 1.55.0,
which went to something else (a menu glyph fix); 1.56.0 was skipped.
No code changes.

## 1.10.0 — 2026-11-13

A minor release on 1.x: invite codes per application and stored as hashes,
the first account from `BOOTSTRAP_CODE`, and an admin API. Additive: every
piece is opt-in, and an application that changes nothing starts, registers
and lists invites exactly as on 1.9.0. Thinginator adopts it first; the
browser half is `@inator/ui-kit` 1.55.0.

### Added

- `invite_code_prefix` on `create_auth_bundle` (and `InvitesConfig`,
  `AuthConfig`): codes read `THING-XXXX-XXXX-XXXX`, 12 letters without
  0/O/1/I (60 bits). A typed code is matched in any case, with or without
  dashes, spaces and the prefix; `WI-` codes and the old `WI-XXXX-XX` keep
  redeeming (six letters only after `WI` or no prefix, so a six-letter app
  prefix never shortens a prefixless twelve-letter code). `generate_invite_code`, `invite_code_key`, `hash_invite_code`.
- `InviteCodeHintMixin` (`code_hint` column): the table keeps the SHA-256 of
  each code and its last four characters, never the code. Only the POST
  that creates an invite answers the code; lists answer `HashedInviteOut`
  (`id`, `hint`, `code: null`). `DELETE /invites/by-id/{id}` revokes by id;
  `DELETE /invites/{code}` still works with the code.
  `hash_plaintext_invite_codes(op.get_bind(), prefix=...)` converts an
  existing table in the application's migration; codes already handed out
  keep redeeming.
- `bootstrap=bootstrap_from_env()`: while the database has no user,
  `POST /auth/register` takes `BOOTSTRAP_CODE` in `invite_code` (constant
  time) and the account is the admin; a `kit_settings` row claimed in the
  same transaction lets one of two simultaneous first registrations
  through (the other gets 409 `bootstrap_already_claimed`). Once a user
  exists the variable is ignored. `setup_inator_app` then refuses to start
  with no user and no code (`BootstrapCodeRequired`: "no users yet: set
  BOOTSTRAP_CODE") and logs one warning, without the value, when users
  exist and the code is still set. Nothing generates, prints or logs a code.
  A code longer than the 64 characters `invite_code` carries raises
  `BootstrapCodeInvalid` (without the value) at `bootstrap_from_env()`.
- `setting_model=` (`KitSettingMixin`, table `kit_settings`): instance
  settings in the database — `registration.mode` (`invite`, `open`,
  `closed`; 403 `registration_closed`), `invites.creators` (`all`,
  `admins`; 403 on `POST /invites` for the others) and
  `invites.default_expires_in`. `GET /auth/registration` tells the sign-up
  page which mode is in force (`bootstrap` while no account exists);
  `GET /invites/settings` tells the invite panel whether the caller may
  create one.
- The admin router (`create_admin_router`, `AuthBundle.admin_router`, built
  with `setting_model`, mounted by `setup_inator_app`), admins only (403
  `admin_required`): list accounts with last seen, disable (revokes browser
  sessions, deletes API tokens, blocks sign-in with 403 `account_disabled`)
  and enable, a one-time password-reset code shown once (stored as a hash;
  redeemed at `POST /auth/password-reset`, which ends the sessions), grant
  and revoke admin, delete through the application's `delete_user_fn`
  (`UserDeletionRefused` → 409), and `GET`/`PATCH /admin/settings`. The last
  enabled admin cannot be demoted, disabled or deleted, by themselves
  either (409 `last_admin`), under concurrency too: the admin rows are
  locked. Needs `AdminUserFieldsMixin` on the user (`disabled_at`,
  `password_reset_hash`, `password_reset_expires_at`). The routes are
  one-call adapters over `AdminService`, whose commands own their
  transaction (`AdminUnitOfWork`) and raise `AdminError` refusals;
  `setup_inator_app` renders those with `ADMIN_ERROR_CATALOG`
  (`install_admin_error_handler`). Request bodies refuse unknown fields.
- Every dependency that admits a user (access JWT, API token, refresh)
  refuses one with `disabled_at` set.

### Changed

- docs/application-architecture.md § Shared feature modules: a shared
  module still comes from an application's working code, unless the kit
  ships it first; then its doc names the first application and the client
  release it pairs with, and it stays provisional until that application
  runs it. `admin` is the first (Thinginator, `@inator/ui-kit` 1.55.0).

### Deprecated

- `ensure_first_invite` and the startup seed of a bootstrap invite, with
  `python -m inator_backend_kit.bootstrap_invite`: pass
  `bootstrap=bootstrap_from_env()` instead. `setup_inator_app` keeps seeding
  for an application that does not, without a warning; calling
  `ensure_first_invite` yourself warns. A table that keeps hashes refuses it.

## 1.9.0 — 2026-11-06

A minor release on 1.x for fitnessinator3000's switch onto
`inator_backend_kit.equipment`. Additive: a `test_connection` hook without
the new keyword is called as before.

### Added

- `test_connection(config, *, equipment_id=None)`: a provider's test hook that
  declares the keyword `equipment_id` by name (a `**kwargs` wrapper does not
  count; `TargetedTestingProvider` is its protocol) is told which stored equipment it tests
  (the id on `POST /equipment/{id}/test` and on a draft test naming
  equipment of the same provider, None otherwise), so the application can
  refuse to disturb a device its runtime is using (a treadmill a workout
  holds).

## 1.8.0 — 2026-11-06

A minor release on 1.x: the shared Equipment backend
(`inator_backend_kit.equipment`, PR #98), provisional until
fitnessinator3000 runs on it. Additive: nothing changes until an
application mounts the router. The browser half is `@inator/ui-kit` 1.25.0.

### Added

- `inator_backend_kit.equipment`: the shared Equipment backend, generalised
  from fitnessinator3000's integrations so that it and cookinator3000 serve
  one page (docs/equipment.md). A provider contract (`ProviderManifest` with
  a `ConfigField` settings form, capabilities, `extensions`; optional
  `validate_config`, `redact_config`, `test_connection` hooks), a
  `ProviderRegistry` that loads an application's entry-point group, an
  `EquipmentService` and `create_equipment_router` (list, create, update,
  delete, saved and draft connection tests, diagnostics, `diagnostics` and
  `status` SSE streams), an in-memory `EquipmentStateHub` for the device
  runtime, the `EquipmentUnitOfWork` port (an `equipment` repository that
  never commits) with `EquipmentRecordMixin`, `SQLAlchemyEquipmentUnitOfWork`
  and `equipment_unit_of_work_factory`, and `EQUIPMENT_ERROR_CATALOG`. Each
  command owns its transaction and an update locks the row it computed
  from. Secret settings are stored apart, never answered or logged, kept
  when an update leaves them blank, removed only by `clear_secrets`, and
  masked wherever a provider quotes them, in stream frames too after a key
  changes while the stream is open, and after an update replaced one
  (the state source remembers retired values: `retire_secrets`,
  `retired_secrets`). Provisional until fitnessinator3000 runs on it
  (docs/equipment.md § Status). Additive: nothing changes until an
  application mounts the router.

## 1.7.0 — 2026-11-06

A minor release on 1.x: Web Push for the fleet's PWAs (`inator_backend_kit.push`,
the new `push` extra, PR #99). Additive: nothing changes for an application
that does not import it. The browser half is `@inator/ui-kit` 1.24.0.

### Added

- `inator_backend_kit.push` (the new `push` extra): Web Push for the fleet's
  PWAs. VAPID keys from `WEB_PUSH_VAPID_PRIVATE_KEY` /
  `WEB_PUSH_VAPID_SUBJECT` (`python -m inator_backend_kit.push
  generate-vapid-keys`), a `PushSubscriptionStore` port with a reference
  SQLAlchemy store and model mixins, `create_push_router` (public key,
  subscribe, unsubscribe, optional test notification) and `PushSender`:
  `send` / `replace` / `withdraw` by tag, `TTL`, `Urgency` and `Topic`,
  subscriptions the push service reports gone (404/410) pruned. Endpoints
  only at the known push services; logs carry hosts, never endpoints or keys.
  Additive: nothing changes for an application that does not import it.

### CI

- CI runs Python 3.14.10 (CVE-2026-115557 in 3.14.8) and uv 0.13.6, the
  fleet's pair since ci-kit `da98f1a8`.

## 1.6.0 — 2026-10-29

A minor release on 1.x: the upload commit of 1.4.0 for a batch of files whose
rows commit in one transaction (familyinator3000 audit 2026-10-27 D-P1-3,
PR #95). Additive: consumers need no change until they adopt.

### Added

- `file_storage.write_all_then_commit(store, workspace_id, files, commit,
  committed=...)`: `write_then_commit` for a batch of files whose rows commit
  in one transaction (familyinator3000 audit 2026-10-27 D-P1-3, issue #94).
  One decision for the batch: when the commit fails, every file stays unless
  `committed` answers `False` (known not to have committed); then they all
  go. The disk reserve is asked before each file; a refused or failed write
  part-way removes the files already written and runs no commit. `write_then_commit` is its one-file case and behaves as before.

## 1.5.0 — 2026-10-25

A minor release on 1.x with one deliberate behaviour change: the Unicode
case-folding check is on by default for every application
(PR #91). A C-locale or SQL_ASCII PostgreSQL database now refuses to start an
application that did not opt out; the fleet's databases all fold Unicode, so
nothing in production changes. This is a recorded exception to the 1.x
compatibility policy (below).

### Changed

- `require_unicode_case_folding` is True by default in
  `AlembicMigrationRuntime` (startup migration and preflight) and in
  `PostgresReleaseGate` (before its first step). **A database whose
  `lower()` folds ASCII letters only — a C-locale PostgreSQL database
  (`LC_CTYPE=C`, `initdb --no-locale`) or SQL_ASCII — now refuses to start
  every application**, where before only the applications that passed the
  option refused it. The refusal names the database, its
  encoding, locale provider, locale and `LC_CTYPE`, says how to recreate it
  (a UTF-8 libc locale such as `en_US.UTF-8`, an ICU locale, or the builtin
  `C.UTF-8` of PostgreSQL 17+, then `pg_dump` / `pg_restore`) and how to opt
  out: `AlembicMigrationRuntime(..., require_unicode_case_folding=False)` or
  `PostgresReleaseGate(..., require_unicode_case_folding=False)` for an
  application whose lookups and unique indexes do not rely on `lower()`
  beyond ASCII. SQLite is never refused. `require_unicode_ctype` stays off by
  default.
- **An exception to the stable compatibility policy (1.0.0).** Turning the
  default around breaks the documented 1.x behaviour for one case: an
  application that passed nothing and runs on an ASCII-only database (the
  README promised it would keep migrating there). By the policy that needs a
  major; this ships in a 1.x minor on purpose, following the decision to turn it on
  by default for every application and the round's plan, which made the
  release a 1.x minor. Why it is safe to: the kit's consumers are the fleet's 13 applications, all on one
  PostgreSQL 18.6 whose databases fold Unicode (checked read-only
  2026-10-25), and each moves to 1.5.0 in its own pull request, which
  handles the one case that changes (below).

### Upgrading

- On the fleet's databases nothing changes: all 13 production databases
  (PostgreSQL 18.6, provider libc, `en_US.utf8`) fold Unicode, as do the
  `postgres` images CI runs on. An application that passed
  `require_unicode_case_folding=True` may drop the argument.
- A gate or test that migrates an ASCII-only database on purpose, or builds a
  `PostgresReleaseGate` on a fake connection, passes
  `require_unicode_case_folding=False`: the gate now runs one locale probe
  per scenario database before its first step. In the fleet that is
  healthinator3000's `locales` gate (`PostgresReleaseGate(OWNER)` in
  `scripts/postgres_release_gate.py`, whose `ascii_case_folding` scenario is a
  libc `C` database so that the gate can show the application refusing it);
  it becomes `PostgresReleaseGate(OWNER, require_unicode_case_folding=False)`.

## 1.4.0 — 2026-10-25

A minor release on 1.x: the file storage of 1.2.0 gets streamed downloads
with a cache policy, an upload commit that never removes the file of a row
that committed, and a check that compares a store with its rows, from the
thinginator3000 audit of 2026-10-22 (B3, A12, B4, A5, A6, D7; PR #90),
and a documented one-change path for moving a release gate onto the runner
(PR #89). Additive: consumers need no change until they adopt.

### Added

- Streamed downloads of stored files (thinginator3000 audit 2026-10-22 B3,
  A12): `DiskFileStore.open()` returns a `StoredObject` (the opened file,
  no symlink followed, and its size), and
  `inator_backend_kit.file_responses.stored_file_response()` streams it in
  chunks with `Content-Length`, the download headers the applications
  carried (`content_disposition()`, `nosniff`, sandboxing CSP) and a cache
  policy: `FileCache.IMMUTABLE` for content addressed by its file id,
  `REVALIDATE` or `NO_STORE`; with `file_etag()` a matching `If-None-Match`
  is a 304. The applications loaded the whole object into memory per
  download (up to 25 MiB documents in a 1 GiB container) and cached
  authenticated documents for an hour.
- `write_then_commit()` and `CommitCheck` in `file_storage`: the upload
  order (bytes, then the row) with the bytes removed after a failed commit
  only when the transaction is known not to have committed — on PostgreSQL
  by the captured transaction's `pg_xact_status`, so a COMMIT still being
  applied keeps its files (thinginator3000 audit A6, B4). Removing them
  unconditionally left a row without its file when the commit had applied
  but its acknowledgement was lost.
- `inator_backend_kit.file_reconcile`: compare a store directory with the
  rows that name its files — unreferenced objects, rows whose files are
  missing, stale temporaries and spool files, unrecognised entries — with a
  grace period for in-flight uploads, `delete_orphans()` and the operator
  command `reconcile_cli()` (dry run by default, `--delete`) (thinginator3000
  audit B4, A5, D7). `--delete` with a grace under 1 h needs
  `--application-stopped`.

### Docs

- `docs/release-gate-runner.md` «Moving an application gate onto the
  runner»: the move may be one change (the runner replaces the old script in
  the same pull request) when steps 5 and 6 are run and recorded in that
  pull request, as familyinator3000 #140 did; without that record the
  two-step path stays (PR #89).

### Upgrading

- Nothing changes until an application adopts. `FileStore`, the protocol,
  gains `open()`; a test double typed against it needs one.
- Adopting `stored_file_response()`: a test harness that calls the ASGI app
  with its own `receive()` must not answer `http.disconnect` right after the
  request body. A streamed response listens for the disconnect and stops,
  so such a harness reads an empty body (thinginator3000's did). Make the
  second call wait (`await anyio.sleep_forever()`), as a connected client
  does; `httpx.ASGITransport` already does.

## 1.3.0 — 2026-10-25

A minor release on 1.x: the release-gate runner gets the one step that kept
familyinator3000, thinginator3000, cookinator3000 and todoinator3000 on
their own gate scripts, and three conveniences and fixes from the
familyinator3000 audit of 2026-10-22 (issue #85, PRs #86 and #87). Additive:
consumers need no change; the fixes change only what was a failure.

### Added

- `ConcurrentEntrypoints`, a release-gate runner step (and
  `PostgresReleaseGate.run_entrypoints_concurrently`): several copies of the
  migration entrypoint start at the same moment on one scenario database and
  must all succeed, which proves that concurrent startups serialise on the
  migration lock. familyinator3000, thinginator3000, cookinator3000 and
  todoinator3000 each carried this check as `_verify_parallel_migrations`,
  the one scenario that kept them off the runner (issue #85).
  `PostgresReleaseGate.run_module` takes an optional `timeout`.

- `run_cross_workspace_probes(..., fresh_own_ids=...)`: called with the
  route key before each write control, sync or async; the ids it returns
  replace A's for that control. A control that deletes or merges then
  consumes a row of its own, not one a later control needs (familyinator3000
  audit 2026-10-22: its probe harness reported A's own DELETE controls as
  refused after an earlier DELETE took their row; issue #85). The README
  gains «How to adopt the probe», step by step.

### Fixed

- `INATOR_TEST_POSTGRES_URL` without a driver (`postgresql://…`) now means
  asyncpg. SQLAlchemy's default is psycopg 3, which no application installs,
  so such a URL failed every PostgreSQL test on its import although the
  documentation promised any driver (familyinator3000 and cookinator3000
  audits; issue #85). A URL with a driver is used as it is.
- `canonical_timezone_name`, `iana_timezone` and `IanaTimezoneName` refuse a
  name with a part longer than a file name may be (255 bytes) as an unknown
  zone; the zone lookup's `OSError` (`ENAMETOOLONG`) escaped before. Through
  `IanaTimezoneName` that was a 500: its 255-character limit lets in 200
  Cyrillic or accented letters, which are 400 bytes. Any other I/O failure
  of the lookup stays an error.

### Upgrading

- Nothing to change. An application that moves its release gate onto the
  runner maps `_verify_parallel_migrations` to `ConcurrentEntrypoints` as
  the first step of its fresh scenario (docs/release-gate-runner.md,
  «Moving an application gate onto the runner», step 3).
- A test suite that sets `INATOR_TEST_POSTGRES_URL` without a driver now
  runs on asyncpg instead of failing on `import psycopg`.

## 1.2.0 — 2026-10-25

A minor release on 1.x: file storage, photo decoding, a file-store launcher
and its release-gate probe, extracted from the copies familyinator3000,
thinginator3000 and cookinator3000 carried (familyinator3000 audit of
2026-10-22, cookinator3000 audit E-P2-2). Additive: four new modules and a
`photos` extra; nothing existing changes, and consumers need no change until
they adopt (see Upgrading).

### Added

- File storage and photos for applications that keep uploads on disk, from
  the copies familyinator3000, thinginator3000 and cookinator3000 carried
  (familyinator3000 audit 2026-10-22, cookinator3000 audit E-P2-2; issue
  #82). Each is imported from its module; `photos` needs the new `photos`
  extra (Pillow 13):
  - `inator_backend_kit.file_storage.DiskFileStore`: atomic, fsynced writes
    under server-made `<workspace>/<file>.<variant>` paths, a failed write
    leaves no variant behind, reads never follow a symlink, the
    `DiskSpaceGuard` reserve; `FileStore` is its protocol.
  - `inator_backend_kit.photos.PhotoDecoder`: JPEG/PNG/WebP/AVIF by their
    bytes, decoded one at a time within a per-format pixel budget, at a
    reduced JPEG scale, with lossless/hierarchical JPEG frames refused, MPO
    read as JPEG and multi-scan JPEGs held to their declared size; upright
    WebP thumbnail, optional viewer preview and portrait squares without
    metadata. The refusal, the edges, the qualities and the budget are the
    application's. Also `clean_name`, `download_name`, `is_pdf`,
    `is_plain_text`, `sha256` and the type constants.
  - `inator_backend_kit.runtime_launcher.launch()`: the root launcher that
    hands a file store to 10001:10001, spools multipart uploads on it, drops
    every privilege and execs the API; the application keeps a short
    `python -I -S` script that adds its virtualenv and calls it.
  - `python -m inator_backend_kit.storage_probe`: the release-test probe that
    the launcher handed a fresh root-owned store over.

### Upgrading

- Nothing changes for a consumer that does not adopt. To adopt: depend on
  `inator-backend-kit[photos]` (Pillow), replace the local store with
  `DiskFileStore(root, guard, variants=<Variant>)`, the decoder with a
  module-level `PhotoDecoder(refuse=<the app's 422>, ...)` whose
  `max_decoded_pixels` the app re-exports if its tests patch the budget, the
  launcher body with `launch(sys.argv[1:], storage_root=..., storage_name=...)`
  under the existing `-I -S` stub, and the release-test probe command with
  `python -m inator_backend_kit.storage_probe --root <store>
  --hold-ready-file <the existing ready file>` (it imports no application
  settings). The README's «File storage and photos» shows each.

## 1.1.0 — 2026-10-23

A minor release on 1.x: text a database can store and a multipart reader that
keeps the body limit's 413. From the familyinator3000 audit of 2026-10-22
(A-P1-1, A-P2-2, D-P2-1). The additions are backward compatible. Two checks are
stricter on purpose: a NUL or a lone surrogate, which used to be stored (SQLite)
or answer 500 (PostgreSQL), is a 422 now; and a control character or a line
break in one of the kit's own one-line fields (profile fields, token name,
invite note), which every database used to store, is a 422 now, as inside the
sign-in username (see Upgrading). Consumer adoption is separate from this kit
release.

### Fixed

- A NUL in a request string answered 500 on PostgreSQL (the database refuses it;
  SQLite stored it). Every `bounded_string` now refuses NUL and lone surrogate
  halves with a 422 item naming the field (`loc`, type `text_unstorable`), on
  every database. The kit's own text fields use the stricter single-line policy
  below: the `PATCH /auth/me` profile fields (`email`, `locale`, `avatar_url`
  and any other, also at registration), the API token name and the invite note.
  The anonymous sign-in username and the registration invite code, which are
  looked up as given, refused a NUL with a 500 on PostgreSQL too; they answer
  FastAPI's 422 validation list now (the username with the single-line policy;
  the invite code only for NUL, so a pasted code with a line break still
  redeems). `DELETE /invites/{code}` with a NUL in the code answered 500 there
  as well; it answers the 404 of an unknown code now.
- An upload over its route's body limit answered as a malformed form when the
  route caught Starlette's `HTTPException` around `request.form()`:
  `RequestBodyRejected` is its subclass, so the 413 became the route's own
  "missing file" answer. `read_multipart_form` keeps it (below).

### Added

- `bounded_string(..., single_line=True)` also refuses a control character (Tab,
  LF, CR, every other C0 control, DEL, C1) and U+2028 / U+2029 with
  `text_not_single_line`, for names, titles and labels. Multi-line text keeps
  its line breaks and tabs. `storable_text(single_line=...)` is the same check
  as Pydantic metadata, `validate_storable_text` the plain function;
  `TEXT_UNSTORABLE` / `TEXT_NOT_SINGLE_LINE` are the error types.
- `replace_unstorable_text` / `replace_unstorable_json`: replace NUL and lone
  surrogates (U+FFFD by default) in input that must be kept, such as an imported
  file or telemetry; a JSON key with one is dropped.
- `read_multipart_form(request, malformed=..., not_multipart=..., max_files=,
  max_fields=, max_part_size=)`: a route's own multipart form, read within the
  route's body limit. An over-limit body answers 413 `request_body_too_large` (a
  stalled one 408) in the kit's shape; a broken form, or one past the limits,
  raises the route's `malformed()`; a body that is not `multipart/form-data`
  raises `not_multipart()` (default `malformed()`).

### Upgrading

- No code has to change, but two refusals are new. A NUL or lone surrogate in a
  bounded string used to be stored (SQLite) or answer 500 (PostgreSQL); it gets
  422 now. A NUL in the sign-in username or the invite code used to answer 401 /
  400 `invite_code_invalid` (SQLite) or 500 (PostgreSQL); it gets 422 now.
  `DELETE /invites/{code}` with a NUL answers 404 on PostgreSQL too. A Tab, line
  break or other control character in a profile field (`PATCH /auth/me`,
  registration), an API token name or an invite note used to be stored on every
  database (inside the sign-in username it answered 401); it gets 422
  `text_not_single_line` now, a deliberate narrowing of those fields within 1.x
  (they are shown and used as one line). A client that relied on storing such a
  value has to send it without the control characters.
- Applications should move their own free-text request fields onto
  `bounded_string` (single-line for names, titles and labels), and replace a
  `try: await request.form(...) except StarletteHTTPException` with
  `read_multipart_form`. Local copies this covers: familyinator
  (`contracts/name_forms.py`, `domain/gedcom/lines.py`, `media_uploads.py`,
  `import_uploads.py`), dashinator (`plugins/definitions.py` billing note),
  cheatinator (`contracts/protocol.py` telemetry), thinginator
  (`file_uploads.py`), cookinator (`photo_uploads.py`).

## 1.0.0 — 2026-10-18

The first stable release establishes the existing 0.28.0 public behavior as
the 1.x compatibility baseline. This release changes only release metadata
and documentation: no runtime, dependency, schema or migration changes are
introduced, and existing 0.28.0 consumers need no code changes.

### Stable compatibility policy

- Documented public APIs, configuration contracts and wire behavior follow
  semantic versioning: backward-compatible fixes ship in patch releases and
  backward-compatible additions ship in minor releases.
- Breaking changes to those public contracts require a new major version.
  Deprecations are documented before removal; deprecated public APIs remain
  available throughout 1.x.
- Private implementation details are not public compatibility contracts.
  Python 3.14 remains the minimum supported Python version for this release.
- Consumer upgrades and application releases are separate from publication
  of the kit; pin the chosen kit version and regenerate the consumer lockfile.

## 0.28.0 — 2026-10-18

A minor release on 0.x: migrated PostgreSQL test databases and token-checked
work-queue leases. These APIs are additive; existing applications need no
changes. Consumer adoption is separate from this kit release.

### Added

- `inator_backend_kit.testing.postgres_migrated_database` (#36): a scratch
  PostgreSQL database migrated once per session to the application's Alembic
  head (the application overrides `postgres_alembic_config` with its
  `alembic.ini`), reset before every test to what the migrations left:
  `TRUNCATE` of every table, the migrations' own rows restored, every
  sequence back where they left it, with the application's own triggers
  off meanwhile. A truncate rather than a rolled-back
  transaction, because the applications' units of work commit, build their
  own engines and sessions, and the claims under test need concurrent
  connections. `migrate_test_database` and `MigratedTestDatabase.reset()`
  are the same steps for a gate script.
- `inator_backend_kit.testing.create_test_database` / `drop_test_database`.
  `postgres_database` uses them, so its scratch databases now fold case
  beyond ASCII on a server initialised with the `C` locale too: such a
  database is recreated from `template0` with `C.UTF-8` (builtin provider on
  PostgreSQL 17+). On a server whose default already folds Unicode nothing
  changes.
- `inator_backend_kit.leases.LeaseQueue` (#35): a lease on the rows of a
  work-queue table. `claim` takes due, unheld rows with `FOR UPDATE SKIP
  LOCKED` under one token, an expiry and one more attempt, and reclaims
  expired leases; `complete` / `fail` / `extend` are token-checked and say
  when the lease was lost; `complete` can reopen a recurring job, whose
  attempts then start over; `fail` retries after a backoff, or closes the row
  at `max_attempts` or on a permanent error, and can give the attempt back
  for a rate limit. A row whose worker died during its last attempt is closed
  with `EXPIRED_ON_LAST_ATTEMPT` instead of being offered forever (the netrun
  outbox bug). Column names are configurable (`LeaseColumns`). It is the
  claim-and-hold shape netrun (outbox, scan jobs), fitness (Healthinator
  outbox), cheat (replay chunks) and dash (OAuth polls) hand-roll; one-shot
  `SKIP LOCKED` sweeps and row allocations (health, mail, steam) and
  fitness's fenced workout leases are other shapes and stay in the apps.

### Changed

- The kit's PostgreSQL CI job runs a second server initialised with
  `--no-locale` for the Unicode scratch-database test.

## 0.27.0 — 2026-10-15

A minor release on 0.x: an application's own database defaults that the
environment still overrides, and page cursors bound to the query they were
issued for. Nothing has to change in an application; one with a tracked
OpenAPI document regenerates it.

### Added

- `engine_config_from_env(defaults={...})`: an application's own defaults
  for `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_STATEMENT_TIMEOUT_SECONDS` and
  `DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS`, keyed by the `EngineConfig`
  field; the environment still overrides each. Until now keyword arguments
  won over the environment, so an application with a smaller pool or
  shorter timeouts (todo, mail, cheat, fitness, steam) re-parsed all four
  variables itself (todoinator3000 audit 2, 2026-10-15, K-1).
- `CursorCodec.encode(..., query=...)` / `decode(cursor, query=...)`: a
  cursor bound to the request it was issued for (filters, day, list,
  workspace). A cursor used with another query raises `CursorQueryMismatch`,
  answered 400 `cursor_query_mismatch` like every other refused cursor; the
  cursor carries a fingerprint, not the values. todo, health and mail
  compared their filters by hand under their own codes
  (`todo.timeline_cursor_mismatch`; health and mail `cursor_filter_mismatch`).

### Upgrading

- Nothing has to change. An application that reads the four `DB_*`
  variables itself can pass its defaults instead and delete its copy. The
  kit reads `0` for a timeout as "the server's setting" and bounds a timeout
  only by PostgreSQL's maximum; an application whose copy refused `0` or set
  a lower maximum names that in its own CHANGELOG when it switches.
- `CURSOR_ERROR_CODES` gains `cursor_query_mismatch`, so every route
  documented with `cursor_error_responses()` or `CURSOR_ERROR_RESPONSE` lists
  it: an application with a tracked OpenAPI document regenerates it on the
  bump (the check fails until it does). Cursors issued without `query=` decode
  as before. An application that moves its own filter prefix into `query=`
  changes its cursor format: a cursor a client holds across that deployment
  is refused once with a 400 and the client starts the listing again.

## 0.26.1 — 2026-10-14

A patch release on 0.x: a statement cut off by a statement or lock timeout is
a 503 "busy, retry" instead of a 500. Nothing has to change in an
application.

### Fixed

- A request whose statement was cut off by a timeout answered a bare 500
  "Internal Server Error" with a traceback in the log. On PostgreSQL that is
  SQLSTATE 57014 (any statement over `statement_timeout`, set by
  `EngineConfig`; usually a write queued behind another transaction's lock,
  which is likely to succeed a moment later, but a slow read too) or 55P03
  (`lock_timeout`, `NOWAIT`). `setup_inator_app` now answers it with 503
  `{"detail": {"code": "database_busy", ...}}` and `Retry-After: 5`, logs
  one warning line with the SQLSTATE and without the statement, and leaves
  every other database error a 500 (healthinator3000 audit, 2026-10-14,
  B-P3-1). **API clients see 503 with `Retry-After` where they saw 500.**

### Added

- `setup_inator_app(database_busy_retry_after_seconds=5)`: the delay, or
  `None` for no handler. `make_database_busy_handler`, `is_database_busy`,
  `DATABASE_BUSY_CODE` / `DATABASE_BUSY_MESSAGE`, and
  `DATABASE_BUSY_RESPONSE` for the OpenAPI document:
  `declare_dependency_error_responses(get_db, DATABASE_BUSY_RESPONSE)` lists
  the 503 on every route that runs the session dependency.

### Upgrading

- Nothing has to change; the OpenAPI document is unchanged until an
  application declares `DATABASE_BUSY_RESPONSE`. An application that set
  statement or lock timeouts declares it and regenerates its tracked
  document. One that registered its own `DBAPIError` handler before
  `setup_inator_app` passes `database_busy_retry_after_seconds=None`, or
  registers its handler after the call. A handler for a base class
  (`SQLAlchemyError`, `StatementError`) is shadowed whatever the order,
  because Starlette picks the most specific class: pass `None` and call
  `is_database_busy` from that handler. No fleet application registers
  one.

## 0.26.0 — 2026-10-13

A minor release on 0.x: a test helper that keeps an application's HTTP
error catalog complete. Nothing has to change in an application.

### Added

- `inator_backend_kit.error_catalog_testing`:
  `assert_application_error_catalog_complete(package, catalog)` fails when an
  application raises an `ApplicationError` code that has no HTTP catalog
  entry, or one registered under another kind; the fail-closed handler
  answers both with the generic 500. It names each `file:line`, reads call
  sites, subclass `__init__`s and factories that forward a `code` parameter,
  and reports codes it cannot read statically.
  `find_raised_application_errors` and
  `find_application_error_catalog_problems` return the data. Found by the
  cheatinator3000 audit of 2026-10-13: two icon codes answered 500 instead of
  503 in production.

### Upgrading

- Nothing has to change. To adopt it, add one test per application (see
  "Register the public error catalog" in `docs/new-application.md`). The
  helper imports every module, so the test needs the environment the app's
  settings read at import: cheatinator3000's `tests/conftest.py` sets it;
  healthinator3000 sets `DATABASE_URL` and `JWT_SECRET` per test module, so
  its test sets them too (excluding `app.config` does not help, nearly
  everything imports it). A module that still cannot be imported goes into
  `exclude_modules`.

## 0.25.2 — 2026-10-13

A patch release on 0.x: the bootstrap invite's startup hint works in the
fleet's images. Nothing has to change in an application.

### Fixed

- The startup log line after a bootstrap invite is seeded named
  `python -m inator_backend_kit.bootstrap_invite`. In the fleet's images the
  kit lives in `/app/backend/.venv`, which is not on `PATH`, and
  `docker compose exec` skips the entrypoint, so that bare `python` answered
  `No module named 'inator_backend_kit'`. The line now names the interpreter
  that runs the app (`sys.executable`, shell-quoted), e.g.
  `/app/backend/.venv/bin/python -m inator_backend_kit.bootstrap_invite`.
  The command's `--help` and its argument errors name it the same way.
  `BOOTSTRAP_INVITE_COMMAND` keeps its value; the README shows the venv
  command.

### Added

- `inator_backend_kit.bootstrap_invite.operator_command()`: the command that
  prints the bootstrap invite, run by the current interpreter (what the log
  line and `--help` show), and `bootstrap_invite.MODULE_COMMAND`, its bare
  form, which `invites.BOOTSTRAP_INVITE_COMMAND` now aliases.

### Changed

- `AlembicMigrationRuntime._refuse_ascii_only_case_folding` is now
  `_refuse_unsupported_locale` (private; it runs both the case-folding and
  the `LC_CTYPE` check). No application in the fleet overrides it.

### Upgrading

- Nothing has to change. An application whose README names the venv
  interpreter (cheatinator3000, healthinator3000) is already right; one that
  documented a bare `python -m inator_backend_kit.bootstrap_invite` or a
  workaround for it can point at the log line instead.

## 0.25.1 — 2026-10-12

A patch release on 0.x: one additive opt-in that fills a gap an application
worked around in its own code. Nothing changes for an application that does
not pass it.

### Added

- `AlembicMigrationRuntime(require_unicode_ctype=True)` and
  `PostgresReleaseGate(require_unicode_ctype=True)`: for an application that
  relies on a feature classifying characters by the database's libc
  `LC_CTYPE`, such as `pg_trgm`. `upgrade()`, `preflight()` and the gate
  (before its first step) refuse a PostgreSQL database whose `LC_CTYPE` is
  `C` or `POSIX`, at the same point as `require_unicode_case_folding` and
  with a sentence naming the database, encoding, provider and `LC_CTYPE`.
  This catches a builtin `C.UTF-8` database created on a cluster initialised
  with `C`: its `lower()` folds Unicode, so the case-folding check accepts
  it, but `pg_trgm` takes every non-ASCII letter for a word separator
  (`show_trgm('Привіт')` is empty). `inator_backend_kit.database_locale`
  has the probe as `character_type_problem(query)` and
  `unicode_character_type_problem(connection)`. SQLite is never refused.

### Upgrading

- Nothing has to change. `require_unicode_case_folding=True` alone behaves
  as in 0.25.0 (mailinator3000 passes it and keeps its behaviour). An
  application that refuses a `C` `LC_CTYPE` in its own runtime subclass
  (healthinator3000's `HealthMigrationRuntime`) passes
  `require_unicode_ctype=True` instead and deletes the subclass.

## 0.25.0 — 2026-10-12

A minor release on 0.x from the follow-up round of the kits fixes of
2026-10-12. Two safer defaults that every application already chose or does
not notice, an operator command instead of a code in the logs, and
deprecations of public API no application uses (removal in 0.26.0). No
application needs a code change or an OpenAPI regeneration to bump.

### Changed

- `create_auth_bundle(..., token_requires_password=True)` is the default
  (K1-P2-3): `POST /tokens` requires the current password, so a stolen
  access token alone cannot mint a long-lived API token. Every application
  already passed `True`. It needs `login_rate_limit_per_minute` (on by
  default); an app that turns the login limit off must pass
  `token_requires_password=False` or `create_auth_bundle` raises
  `ValueError`. `TokensConfig(require_current_password=...)` keeps its
  `False` default.
- The bootstrap invite (K1-P3-7) expires after 7 days
  (`ensure_first_invite(..., expires_in="7d")`,
  `setup_inator_app(..., bootstrap_invite_expires_in="7d")`; `"never"` keeps
  it until used; the expiry is set when the invite model has `expires_at`).
  Its code is no longer printed to stdout: the startup line says it was
  generated, when it expires and which command prints it. While no invite has
  ever been redeemed, a start seeds a fresh one when the last one expired or
  was revoked unused, so an install nobody entered within 7 days is not
  locked out. A bad lifetime raises `ValueError` when wiring.

### Added

- `python -m inator_backend_kit.bootstrap_invite [--database-url URL]
  [--table invite_codes]`: prints the code of the redeemable bootstrap invite
  (no creator, not used, not revoked, not expired) alone on stdout, its
  expiry on stderr; exit 1 when there is none. It reads `DATABASE_URL` by
  default. `read_bootstrap_invite(url, table=...)` is the same as a function.
  `invites.BOOTSTRAP_INVITE_COMMAND`, `invites.DEFAULT_BOOTSTRAP_INVITE_EXPIRES_IN`.

### Deprecated

Each warns with `DeprecationWarning` and is removed in 0.26.0 (K1-P3-2):

- `inator_backend_kit.fastapi_contracts` (`fastapi_contract_snapshot`,
  `fastapi_contract_inventory`, `FastAPIContractPolicy`, …): no application
  or ci-kit uses it. Warns on import.
- `inator_backend_kit.workspace_twin_testing`: no application adopted it.
  Warns on import.
- The stateless auth contract (`create_auth_router` / `create_auth_bundle`
  without `browser_session`: `POST /auth/refresh` with the refresh token in
  the body, neither rotated nor revocable). Every application runs browser
  sessions. Warns when the router is built.

### CI

- The PostgreSQL 17.10 leg of `postgres-release-gate` is gone: every
  application's release gate pins PostgreSQL 18.4, production's major.

### Upgrading

- Bump and relock. Nothing else is required for an app that passes
  `token_requires_password=True` (all do) and a `browser_session` (all do).
- Operator docs: replace `docker compose logs app | grep -A1 'Bootstrap invite
  generated'` with `docker compose exec app python -m
  inator_backend_kit.bootstrap_invite` (README of health, mail, money, movie).
  An existing install keeps its invites; a bootstrap invite created by an
  older kit has no expiry and keeps working until used.
- An app test that builds `create_auth_router` without `browser_session`, or
  imports the two deprecated modules, now sees a `DeprecationWarning`;
  `-W error` turns it into a failure.

## 0.24.0 — 2026-10-12

A minor release on 0.x from the wave-3 notes of the kits fixes of
2026-10-12: additive helpers, and the docs pages load pinned, checked assets.
Nothing to edit in an application to bump; regenerate `docs/openapi.json` only
where a route adopts `cursor_error_responses`.

### Added

- `cursor_error_responses(responses=None)` and `CURSOR_ERROR_RESPONSE`: the
  400 `setup_inator_app` answers a refused page cursor with, for a route's
  `responses=` or for `declare_dependency_error_responses` on the dependency
  that decodes it. A 400 the route already documents (from
  `application_error_responses`) keeps its codes and gets the cursor codes in
  the same enum. `CURSOR_ERROR_CODES` lists them. Without it a client
  generated from the document had no case for `invalid_cursor` and the
  `cursor_*_mismatch` codes (netrun #87, movie #86).
- `PeriodicJob(..., stale_after_seconds=)`: readiness reports
  `periodic_job_stale: <name>` once no run has succeeded for that long
  (counted from the job's start before the first success).
- `PeriodicJob(..., drain_on_stop=True)`: stopping the job lets a run in
  flight finish (shielded) before the job stops, for a run that must not stop
  halfway (health's file reconciler). `SupervisedWorkers`'
  `stop_timeout_seconds` is the hard bound: past it `stop()` returns and the
  event loop's teardown cancels the run. Size it for the longest run.
- `API_DOCS_ASSETS`: the docs pages' script and stylesheet URLs with their
  SHA-384.

### Changed

- The docs pages (`/docs`, `/redoc`) load Swagger UI 5.33.1 and ReDoc 2.5.4
  from jsDelivr with Subresource Integrity instead of FastAPI's floating
  `swagger-ui-dist@5` / `redoc@2` without it, and ReDoc no longer loads Google
  Fonts (it uses the system font). `API_DOCS_CONTENT_SECURITY_POLICY` drops
  `fonts.googleapis.com` / `fonts.gstatic.com`. The pages are served by the
  kit at FastAPI's `docs_url` / `redoc_url`; the OAuth2 redirect page is
  FastAPI's.
- `testing.sqlite_test_engine` / `sqlite_test_sync_engine` set
  `PRAGMA synchronous=OFF`: a test database is thrown away, and syncing every
  commit to disk made movie's backend suite 2-3 times slower.

### Docs

- `docs/application-architecture.md` § Legacy migration: `CursorCodec.decode()`
  needs no app error around it since 0.23 (the kit answers 400), and how to
  publish that 400.

### Upgrading

- Nothing is required. The kit replaces FastAPI's pages at the app's
  `docs_url` / `redoc_url`, wherever the app put them (cheat and fitness set
  them from their own switch); a docs page an app serves itself under another
  path is left alone. A `swagger_ui_parameters` / `swagger_ui_init_oauth` set
  on the app still applies.

## 0.23.0 — 2026-10-12

A minor release on 0.x from the kits audit of 2026-10-12 (PRs #64, #65,
#66). Mostly additive helpers that applications can adopt instead of their
own copies. The bump needs attention for the behaviour changes under
Upgrading, chiefly: the dependency floors follow the fleet's SQLAlchemy 2.1
stack, sign-in/registration refusals carry a code (their body shape
changes), and a preflight validator no longer admits an unstamped database.
Regenerate `docs/openapi.json` and the frontend types.

### Upgrading

- The kit now requires `sqlalchemy>=2.1`, `fastapi>=0.142` and
  `alembic>=1.20`, the versions every application already locks; its own
  lock and CI run that stack (SQLAlchemy 2.1.3, FastAPI 0.142.2, Alembic
  1.20.0) with Starlette 1.7.0 (five applications still lock 1.3.1). An
  application still on SQLAlchemy 2.0 relocks with the bump.
- **Sign-in and registration refusals carry a code.** `POST /auth/register`
  and `POST /auth/login` answer `{"detail": {"code", "message"}}` instead of
  `{"detail": "<text>"}`; `message` is the old text. A client that reads
  `detail` through the UI kit's `ApiError` sees the same text; a backend test
  that compares `response.json()["detail"]` with a string compares
  `["detail"]["message"]` (or the code) instead. An invalid username or a
  password the policy refuses now answers 422 with `username_invalid` /
  `password_policy_violation` instead of FastAPI's validation list; the
  published `RegisterIn` schema is unchanged. Regenerate `docs/openapi.json`:
  the documented 400/401/409/422/429 answers of both routes list their codes.
- **A non-empty database without an Alembic revision is always refused.**
  Before, passing a `preflight_validator` to `AlembicMigrationRuntime`
  replaced that refusal, so a validator checking only its own rules let such
  a database through. An application that adopts a legacy unstamped schema
  (fitness) passes `allow_unstamped_database=True` and keeps its validator;
  validators that repeat the refusal (netrun, movie) can drop it.
- **API docs pages are on unless `ENABLE_API_DOCS` turns them off.**
  Behaviour without the variable is unchanged (FastAPI serves them). The
  switch closes `/docs` and `/redoc` only; `/openapi.json` stays served, as
  ci-kit's deploy smoke requires and as the six applications with their own
  toggle documented it. The docs pages now load (a CSP for them). An
  application whose own toggle set `docs_url=None` keeps it; it can drop the
  toggle and its docs CSP middleware and keep setting `ENABLE_API_DOCS` as
  before: a blank value is off, and a value outside 1/0, true/false, yes/no,
  on/off now refuses to start.
- A cursor error that reached the handler as a 500 is now a 400 with a code.
  Applications that wrap `decode` keep their own answer; the wrappers can go.
- `security_config_from_env()` refuses a `JWT_ALGORITHM` other than `HS256`,
  `HS384` or `HS512` at start-up; before, such a value started and failed
  every sign-in.

### Added

- `inator_backend_kit.testing` (extra `testing`): SQLite test engines with
  foreign keys on, the `INATOR_TEST_POSTGRES_URL` switch with `postgres_url`
  / `postgres_database` fixtures (`INATOR_TEST_POSTGRES_REQUIRED=1` fails
  instead of skipping), `asgi_client()` and `sign_in()`.
- `run_alembic_env(target_metadata, database_url=...)`: an application's
  whole Alembic `env.py`, with SQLite foreign keys on during migrations.
- `event_stream()` / `ServerSentEvent`: a `text/event-stream` response that
  rechecks access every `recheck_seconds` and ends with one `revoked` event
  when the client lost it, sends keep-alive comments and can end at
  `max_age_seconds`.
- `PeriodicJob`: an interval job for `SupervisedWorkers`; failures are
  logged and the next run comes after the interval; optional readiness until
  the first success.
- `serve_app()` / `app_starter()`: run the app under uvicorn with
  `graceful_shutdown_seconds` (default 5), so an open SSE stream no longer
  keeps the process alive after SIGTERM and the lifespan shutdown runs.
- API docs switch: `setup_inator_app(api_docs=None)` reads `ENABLE_API_DOCS`
  (on when unset); off removes `/docs` and `/redoc`, never `/openapi.json`.
  The docs pages get a CSP that lets Swagger UI and ReDoc load.
- `setup_inator_app` answers a `CursorError` with 400 and the cursor's code
  (`invalid_cursor`, `cursor_*_mismatch`) instead of a 500;
  `cursor_error_handler` for applications that wire their own app.
- `inator_backend_kit.env`: `env_bool`, `env_int`, `env_seconds`,
  `required_env`, `parse_bool`.
- `engine_config_from_env()`: `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`,
  `DB_STATEMENT_TIMEOUT_SECONDS` (60) and
  `DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS` (300); `EngineConfig()` itself
  keeps `None`.
- Stable codes for every refusal of `POST /auth/register` and
  `POST /auth/login` (README "Sign-in and registration refusals").
- `AlembicMigrationRuntime(allow_unstamped_database=...)`.
- `SupervisedWorkers(stop_timeout_seconds=10.0)`: `stop()` waits at most
  that long, logs the workers that ignored their cancellation by name and
  returns, so the shutdown steps after it still run; such a worker is not
  restarted when it ends later. The event loop's teardown still waits for a
  worker that never honours a cancellation (asyncio cancels it again, without
  a bound): a worker must end when cancelled for the process to exit.
- `JWT_HMAC_ALGORITHMS`, the values `JWT_ALGORITHM` accepts.

### Changed

- Release process: a `v*` tag publishes only after the package job **and**
  the PostgreSQL gate pass. Publishing moved out of the `package` job into
  its own `publish` job that needs both and uploads the files the package
  job built (checked against their `SHA256SUMS`); `release-ready` also
  requires `publish` on a tag. Before, a tag whose PostgreSQL suites failed
  was already published when the gate reported.
- CI runs Python 3.14.8; the PostgreSQL gate runs 18.4 (production's major)
  and keeps 17.10 until the applications' release gates leave it.

## 0.22.0 — 2026-10-11

A minor release on 0.x with one opt-in addition (PR #62) and no change an
application must make. Additive: no route or schema changes unless an
application opts in.

### Upgrading

- **No edit needed.** Scopes are opt-in; an application that does not pass
  `token_scopes` (or `TokensConfig.scopes`) sees no change in its routes,
  responses or OpenAPI document.

### Added

- API-token scopes (opt-in): `create_auth_bundle(token_scopes=...)` /
  `TokensConfig.scopes` let `POST /tokens` mint a token narrower than
  `all`; `ApiTokenScopesMixin` adds the `scopes` column (`NULL` = `all`, so
  existing tokens keep working); `require_api_token_scope(request,
  *accepted)` answers 403 `api_token_scope_insufficient` to a token whose
  scopes do not cover the route, and `API_TOKEN_SCOPE_REFUSED` documents it.
  Browser sessions are never narrowed; a guard that runs before
  authentication raises `RuntimeError` rather than passing every token.

## 0.21.0 — 2026-10-11

A minor release on 0.x with one opt-in addition and one fix. Additive: one
new module, no OpenAPI document changes; an application bumps without an
edit.

### Upgrading

- **No edit needed.** The one behaviour change: an HTML answer under
  `api_prefix` now carries `Cache-Control: no-store` instead of `no-cache`
  when the application passes `delivery=` to `setup_inator_app()`.
- Optional: an application that keeps query strings out of the access log
  with its own `uvicorn.access` filter can replace it with
  `install_query_string_free_access_log()`.

### Added

- `inator_backend_kit.access_log.install_query_string_free_access_log()`
  (opt-in): uvicorn access lines keep the path, method and status but not
  the query string, so search terms a user typed stay out of the container
  log. Nothing changes for an application that does not call it. An
  application with its own query-string filter on `uvicorn.access` can
  replace it with this call.

### Fixed

- HTML that an API route serves (a user's uploaded document, for example)
  now carries the API's `Cache-Control: no-store` when `setup_inator_app()`
  also installs delivery hardening. The delivery policy's HTML default
  (`no-cache`, meant for the SPA shell) used to be applied first, so the
  API default never took effect and the browser kept a revalidated copy
  in its disk cache. The SPA shell keeps `no-cache`; a route that sets its
  own `Cache-Control` still keeps it.

## 0.20.0 — 2026-10-07

A minor release on 0.x with one addition, the agent-credential stack shared by
cheatinator and steaminator (audit §4.1, PR #39), and no change to anything an
application already calls. Additive: one new module, no OpenAPI document
changes.

### Upgrading

- **No edit needed** for any application: `AgentCredentials` does nothing
  until an application constructs one.

Optional adoption (audit §4.1: the same credential rules in two apps):

- **Recommended for cheatinator:** build one
  `AgentCredentialPolicy(prefix="chagt_", hash_domain="agent-credential-v1",
  pepper=config.AGENT_CREDENTIAL_PEPPER, pepper_name="AGENT_CREDENTIAL_PEPPER",
  default_lifetime=timedelta(days=365), max_lifetime=timedelta(days=3650))`
  in `transport/dependencies.py` and one `AgentCredentials(policy)` from it.
  Then: `AgentCredentialTokens.issue()` becomes `credentials.issue(now=clock(),
  lifetime=timedelta(days=payload.expires_in_days))`, which also yields
  `expires_at`, so `issue_agent_credential` stops computing it; the
  `select(AgentCredential, Agent)` in `persistence/agent_auth.py` and
  `security/agent_credentials.py` becomes one repository `by_hash` (keep the
  join on agent id and workspace and the `Agent.deleted_at.is_(None)`
  predicate; drop only the `revoked_at`/`expires_at` predicates; under the
  workspace statement scope the lookup runs before any workspace is known,
  so it carries `INCLUDE_ALL_WORKSPACES_OPTION`), and
  `authenticate_agent_token` / the bootstrap authenticator's query become
  `credentials.authenticate(repository, token)`;
  `recheck_credential` in `persistence/realtime.py` becomes
  `credentials.recheck(repository, token, credential_id)`. The stored hashes
  are unchanged (same domain, same pepper); `AGENT_TOKEN_PREFIX` keeps its
  two definitions only until both callers read `policy.prefix`. The
  repository's `revoke_credential` may keep answering `True` for an
  already-revoked row; the kit's `revoke` answers `False` there.
- **Recommended for steaminator:** the same with `prefix="stagt_"`,
  `hash_domain="farm-agent-credential-v1"`, no lifetime and
  `touch_last_used_on_verify=False`; `mark_credential_used` becomes
  `credentials.mark_used(credential)`, `revoke_credential(credential,
  reason=...)` becomes `credentials.revoke(credential, reason=...)` (the
  `revoked_reason` column is written when a reason is given), and
  `looks_like_farm_agent_token` becomes `credentials.looks_like_token`.
  `issuer_may_write`, `active_credential` and `identity_of` stay in the app.
  The module-level `configure_pepper` global goes away: the policy carries
  the pepper from the composition root.

### Added

- `AgentCredentials` and `AgentCredentialPolicy`: issue, authenticate,
  recheck and revoke the bearer credentials machine agents hold, over an
  app-owned repository with one `by_hash` lookup. The policy carries the
  prefix, the `hash_secret` domain, the pepper and its setting name, the
  token length cap, the default and maximum lifetime and whether
  authentication stamps `last_used_at`. `authenticate` refuses a value of
  the wrong shape without a lookup, and an unknown, expired (from the
  instant of `expires_at`) or revoked credential, all as `None`; `recheck`
  re-authenticates a live connection against the credential it was admitted
  with; `revoke` keeps the first revocation and writes `revoked_reason` when
  a reason is given; `credential_state` names a row's state. The stored
  format is the hash both apps already write, proven by tests that carry
  cheatinator's and steaminator's own hashing code as oracles for `chagt_`
  and `stagt_` tokens.

## 0.19.0 — 2026-10-06

A minor release on 0.x with two test tools for workspace isolation (issue
#52), extracted from mailinator3000. Additive: two new modules, nothing
existing changes, no OpenAPI document changes.

### Upgrading

- **No edit needed** for any application, and nothing to regenerate: a bump
  from 0.18.0 changes no route, schema or behaviour. (From 0.17.0, read the
  0.18.0 section: that bump needs the OpenAPI document and the frontend
  types regenerated.)

Optional adoption:

- **mailinator3000** (`backend/tests/test_workspace_isolation.py`): its
  `Tenants` pair, the loop in `reads_of` and `workspace_rows` are what
  `TwinTenants` / `seed_twin_tenants`, `read_snapshot` and
  `workspace_row_snapshot` now provide; the checks "B's rows are missing
  for A" and "A's writes leave B untouched" are `foreign_request_problems`.
  One difference to know before switching: `workspace_row_snapshot` reads
  through the tables, not the mapped classes, so an encrypted column is
  compared as stored (ciphertext) instead of decrypted. That is the
  stricter comparison and needs no keyring in the reading session.
  The sweep script kept outside the repository is replaced by
  `python -m inator_backend_kit.workspace_filter_sweep app -- tests/test_workspace_isolation.py`
  (run on `cf5ac24`: 37 of 69 filters killed by that file alone, 216 s);
  the survivors the audit read as equivalent go into an allow-list file
  with their reasons.
- **netruninator3000, moneyinator3000, steaminator3000** (they run the
  kit's probes): run the sweep once to get the number; add twin tenants if
  it is low.
- **The six applications without any isolation route test**: start with
  `find_unscoped_workspace_tables` and `run_cross_workspace_probes`
  (README, "Testing isolation"), then the twin tenants.

### Added

- `inator_backend_kit.workspace_twin_testing`, for route tests that fail
  when a query loses its workspace filter: `seed_twin_tenants` seeds two
  workspaces with one application factory, so their natural keys collide
  and a missing filter returns the neighbour's row instead of an empty
  list; `read_snapshot` records everything a tenant reads (and refuses to
  snapshot a refusal) and `snapshot_differences` names what changed;
  `workspace_row_snapshot` returns every column of every row that names the
  workspace, for every table of the metadata with a workspace column (the
  workspace's own row is not among them);
  `foreign_request_problems` sends one tenant's requests that name the
  other's rows and requires the refusal and unchanged rows for each, so a
  route that writes before it answers 404 is caught. The route walk with a
  neighbour's ids stays `run_cross_workspace_probes`.
- `python -m inator_backend_kit.workspace_filter_sweep PATH... [--allow
  FILE] [-- PYTEST ARGS]`: removes each `<x>.workspace_id == <value>`
  comparison in turn (rewritten to the column compared with itself, which
  is always true in a query and on loaded values), and each ownership check
  written with `!=` (rewritten so that it never refuses), runs pytest and
  restores the file, also on Ctrl-C, SIGTERM and SIGHUP. Exit 1 on a survivor
  that the TOML allow-list does not explain and on an allow-list entry
  whose mutant is gone or is killed now; exit 2 when the run could not start
  or proved nothing (an unreadable path or allow-list, no filter to remove,
  tests that fail before any is removed). `--list` prints the mutant keys (file, enclosing
  function, filter text). Filters written as `.in_(...)`,
  `filter_by(workspace_id=...)` or inside a SQL string (one that holds a
  SQL keyword or is handed to `text()`) are reported as not swept. It runs the
  suite once per filter: an audit tool, not a CI step. The same is callable
  as `sweep_workspace_filters(...)`.

### Tests

- The OpenAPI refusal tests of 0.18.0 also hold what its review found
  unheld: the conditions under which `POST /auth/password` lists its 429
  and `api_token_revocation_unavailable` and `POST /invites` its 409; the
  409 of `PATCH /auth/me`, the 400 of an invite revoked twice and the 422
  `api_token_revocation_unavailable`, each driven by a request; the closed
  schema of `OperationOkOut`; and `Set-Cookie` on the refused browser
  refresh. No behaviour changes.

## 0.18.0 — 2026-10-06

A minor release on 0.x that completes the OpenAPI work of 0.17.0 (issues #55
and #56). Nothing an application calls changes and no answer on the wire
changes; the exported OpenAPI document does.

### Upgrading

- **No code edit needed, but the bump alone turns the OpenAPI snapshot check
  red in every application**: regenerate the tracked document and the
  generated frontend types in the same pull request as the bump (the
  application's `export_openapi` script, then `npm run api:generate`).
  What changes: the kit's sign-in, token and invite operations gain the
  responses listed under Fixed, and the schemas of the answers the kit
  computes itself gain `additionalProperties: false` (see Changed).
  Checked by running mailinator3000's backend suite (`origin/main`
  `cf5ac24`, on 0.17.0) against this release: 559 passed; the only two
  failures are its snapshot tests
  (`tests/test_openapi_export.py::test_tracked_openapi_matches_application`
  and `::test_the_contract_does_not_move_with_the_version_the_process_runs_as`),
  green again once `docs/openapi.json` is regenerated. In its document 11 of
  58 operations change (all under `/api/auth`, `/api/tokens` and
  `/api/invites`), six schemas gain `additionalProperties: false`, and no
  operation the application declares changes.
- Generated error types of the kit's routes become wider: new statuses per
  operation, more codes in the `code` enum of a 400 that a workspace-scoped
  `POST /tokens` already listed, and the 422 of `POST /auth/password`
  becomes a union of FastAPI's validation error and the kit's coded body.
  No application reads generated error types today (grep of the ten
  frontends for 0.17.0); one that starts to gets the real shapes.
- An application test that pins the exact set of statuses of a kit route
  (none found in mailinator3000) has to add the new ones.

Optional adoption:

- **Every application**, after regenerating: delete sentences and comments
  that say the refusals of the sign-in routes or their 429 are "not listed
  in the contract yet" (mailinator3000's CHANGELOG has one).
- A handler that calls `limiter.check(request)` in its body, or raises an
  `HTTPException` outside the application's error catalog, can list that
  answer with `declare_dependency_error_responses(handler, ...)`; see
  "Refusals in the OpenAPI document" in the README.

### Fixed

- The kit's own routes list in OpenAPI what their handlers refuse (#56).
  0.17.0 listed only what a route answers before its handler runs, so the
  exported document of every application lacked: 401 on `POST /auth/login`
  and `POST /auth/refresh`; 400 and 409 on `POST /auth/register`; 403 for a
  missing or foreign `Origin` on every sign-in route while browser sessions
  are on; 400 `current_password_invalid`, 403
  `password_change_requires_browser_session`, 422
  `password_policy_violation` (and `api_token_revocation_unavailable` when
  the router has no token model) and 429 `password_change_rate_limited` on
  `POST /auth/password`; 409 and 429 on `PATCH /auth/me`; 400
  `current_password_invalid` and 429 `token_create_rate_limited` on
  `POST /tokens` when it asks for the password, 400 for a refused
  `expiresIn`, 404 on `DELETE /tokens/{token_id}`; 400 and 409 on
  `POST /invites`, 400 and 404 on `DELETE /invites/{code}`; and every 429
  with its `Retry-After` header (sign-in, registration, invite guesses,
  refresh). A route lists only what its configuration allows: no 429 for a
  limit that is switched off, no 403 without browser sessions. A 422 with a
  code is listed next to FastAPI's validation error (`anyOf`), which stays.
- The module docstring of `dependency_error_responses` said a status the
  route documents itself "is left as the application wrote it"; since
  0.17.0 it keeps its description and body schema and lists the refusals
  next to them (#55).

### Added

- `declare_dependency_error_responses` also takes a route's handler
  function: the route then lists what the handler itself refuses, merged
  with the refusals of its dependencies by the same rules. This is how the
  kit's own routes do it.

### Changed

- `HealthResponse`, `VersionResponse`, `AuthAccessTokenOut`,
  `AuthTokensOut`, `InviteOut`, `OperationOkOut` and the logout answer
  extend `StrictResponseModel`, as application-architecture.md asks of
  canonical computed responses; their published schemas say
  `additionalProperties: false` (#55). The kit writes every field of these
  answers, so nothing on the wire changes. An application that uses one of
  them as the `response_model` of its own route and returns more fields
  than the model has would now answer 500 instead of dropping them (none
  does: grep of the ten backends). `WorkspaceOut` and `WorkspaceListOut`
  stay open on purpose: the workspace projection is merged into the
  extensible `/auth/me` answer and applications subclass it.
- `StrictResponseModel` is defined in `api_models`; `application_models`
  and the package export the same class as before.

### Tests

- Four branches of the merge of a dependency refusal into a status the
  route documents itself are pinned (#55): the header merge (a route with
  its own 429 under a limiter keeps `Retry-After`), a top-level `anyOf`
  gaining the refusal as one more alternative, the duplicate check, and the
  two conditions under which a body is treated as a bare `{"detail": ...}`.

## 0.17.0 — 2026-10-05

A minor release on 0.x from the Mailinator audit of 10-05, additive: nothing
an application already calls changes. From 0.13.x, read the 0.14.0 section as
well.

### Upgrading

- **No code edit needed.** The OpenAPI document changes, so an application
  that tracks it regenerates it (and its generated client types) with the
  bump: operations gain the responses listed under Added,
  `WorkspaceOut.kind` becomes `"personal" | "shared"`, and `GET /version`
  answers the named `VersionResponse`. Checked by running
  netruninator3000's backend suite (`origin/main`, on 0.16.0) against this
  release: 336 passed, unchanged; its `export_openapi --check` reports the
  stale document until it is regenerated (36 of its 40 operations gain
  responses; the only existing response entry that changes is the 200 of
  `GET /api/version`; `WorkspaceOut` changes and `VersionResponse` is new).
- A status a route documents itself (`responses=`,
  `application_error_responses`) gains the kit's refusal next to what the
  application wrote; see Added. Generated error types for such a status
  become wider (more codes in the `code` enum, or a union with the
  application's own model). No application reads generated error types
  today (grep of the ten frontends).

Optional adoption:

- **Every application**, after regenerating: delete sentences and comments
  that say the 400, 401, 403, 404, 413 or 429 of the kit are "not in the
  contract yet", and a hand-written override of the generated `User.workspaces` type
  that existed only to narrow `kind` (mailinator3000
  `frontend/src/api/contracts.ts`).
- **mailinator3000** first, then any application with a `lower()` unique
  index or lookup: pass `require_unicode_case_folding=True` to its
  `AlembicMigrationRuntime` (or subclass) and to its `PostgresReleaseGate`,
  and name the requirement in its self-hosting notes. Before turning it on,
  check the production database once: `SELECT lower(chr(196)) = chr(228)`
  must answer true, otherwise the next deploy's preflight refuses it.
- **mailinator3000** (proxy URLs), **steaminator3000** (IMAP hosts and
  identity URLs): replace check-then-dial with
  `OutboundTargetPolicy.require_checked_url` / `checked_host` and dial
  `target.addresses`, never the name; see "Outbound targets (SSRF)" in the
  README.
- A second release-gate server next to one on 5432:
  `release_gate_harness(..., allowed_ports=(5433,))`.
- **mailinator3000**: `asgi_probe_client` now works for ids that need
  percent-encoding (mail addresses); delete the wrapper around its own
  client in `backend/tests/test_workspace_isolation.py`.

### Added

- The OpenAPI document of every application built with `setup_inator_app`
  lists what a route answers before its handler runs: 401 from the kit's
  authentication dependencies; 400, 401, 403 and 404 from the workspace
  dependency; 403 from the role and operation dependencies
  (`workspace_read_only` not on the read methods of an operation
  dependency); 429 with `Retry-After` from a
  `SlidingWindowRateLimiter` used as a dependency; 413 (with the route's own
  limit in the text) and 408 on operations that read a request body, while
  body limits are installed. A dependency counts on the route, on its router,
  in `include_router(dependencies=...)` and inside another dependency. A
  status the route documents itself keeps what the application wrote and
  lists the refusal next to it: the description gains the refusal's text
  and codes; two canonical `{"detail": {"code", ...}}` bodies become one
  whose `code` enum has both sets of codes; a body of another shape stays
  under `anyOf` with the refusal; an entry without a JSON body gets the
  description only.
  `DependencyErrorResponse` and `declare_dependency_error_responses` let an
  application declare the refusals of its own dependencies;
  `install_dependency_error_responses` is for an application that does not
  use `setup_inator_app`. Not covered: a handler that calls
  `limiter.check(request)` itself; the kit's own sign-in, registration
  and refresh handlers, which raise inside the handler; and the body cap on
  a handler that reads the body from `Request` instead of declaring a body
  parameter (it is capped and answers 413, but its operation has no
  `requestBody` to tell).
- `OutboundTargetPolicy.checked_host`, `checked_url` and
  `require_checked_url`, returning a `CheckedTarget` (`host`, `port`,
  `addresses`, `problem`): one resolution, every address judged, and the
  accepted addresses handed to the caller, so a dial pinned to them cannot be
  answered differently than the check was (DNS rebinding). The `resolved_*`
  checks answer as before.
- `AlembicMigrationRuntime(require_unicode_case_folding=True)`: `upgrade()`
  and `preflight()` refuse, before the lock and any validator, a PostgreSQL
  database whose `lower()` folds ASCII letters only (`LC_CTYPE=C`, a builtin
  `C` locale, `SQL_ASCII`), naming the database, encoding, locale provider
  and locale. `PostgresReleaseGate(require_unicode_case_folding=True)`
  refuses a scenario database the same way before its first step.
  `unicode_case_folding_problem(connection)` and
  `case_folding_problem(query)` return the sentence. Off by default; SQLite
  is never refused.
- `release_gate_harness(allowed_ports=...)`, passed to the harness, which
  already had it.

### Changed

- `WorkspaceOut.kind` is `Literal["personal", "shared"]` instead of `str`,
  in `/auth/me` and `/workspaces`. Every application's workspaces table
  already has `CHECK (kind IN ('personal', 'shared'))`; a row with another
  kind would now fail response validation.
- `GET <prefix>/version` (`make_version_router`) is published as the named
  `VersionResponse` (`version: string`, required) instead of an anonymous
  string map. The answer on the wire is the same.

### Fixed

- `workspace_testing.asgi_probe_client` hands the application the decoded
  path, as a server does, and sends `raw_path` encoded once. An id that
  needs percent-encoding (a mail address) reached the handler as
  `a%40example.test`, so the owner's own request missed its row and the
  sweep stopped at its positive control. Ids of unreserved characters are
  unaffected.

## 0.16.0 — 2026-10-02

A minor release on 0.x, additive: nothing an application already calls
changes. From 0.13.x, read the 0.14.0 section as well.

### Upgrading

- **No code edit needed.** The `POST /auth/password` request schema gains an
  optional field, so an application that tracks its OpenAPI document
  regenerates it (and its generated client types) with the bump. Checked by
  running netruninator3000's backend suite (`origin/main`, on 0.13.1)
  against this release: 286 passed; the 2 that failed are its OpenAPI
  freeze tests, which pass once the document is regenerated.

Optional adoption:

- **netruninator3000** first (its kit bump after the 10-02 fixes), then
  any app with API tokens: let the user end every API token with a password
  change. Nothing to set in the backend (`create_auth_bundle` already has the
  token model); turn on the UI kit's `PasswordChangeButton`
  `offer-token-revocation` (UI kit 0.5.12) together with this release, never
  with an older backend kit, which ignores the field.
- **netruninator3000** first: replace its `BackgroundWorkerRuntime` with
  `SupervisedWorkers` (same backoff, the same `background_worker_down: <names>`
  readiness reason). Any app that starts long-lived loops with a bare
  `asyncio.create_task` can do the same; see "Supervised background workers"
  in the README.

### Added

- `POST /auth/password` accepts `"revoke_api_tokens": true`: the user's
  choice to delete every API token of the account in the transaction that
  stores the new hash, the same delete as `token_revoked_on_password_change`,
  which still forces it on every change. Default `false`; only a JSON
  boolean is accepted. A router built without `token_model` refuses it with
  422 `api_token_revocation_unavailable` (`API_TOKEN_REVOCATION_UNAVAILABLE`)
  and changes nothing.
- `SupervisedWorkers` (`inator_backend_kit.background_workers`, also
  `BackgroundWorker` and `BACKGROUND_WORKER_DOWN`): named long-lived
  background tasks for one process. A worker that raises or returns is
  logged and restarted after a delay that doubles up to a cap (1 s to 60 s by
  default) and starts over after a healthy run; while one waits for its
  restart, `readiness_check` answers `NotReady("background_worker_down:
  <names>")`. `start(workers)` / `stop()` fit FastAPI startup and shutdown
  handlers.

## 0.15.0 — 2026-10-02

A minor release on 0.x, additive: nothing an application already calls
changes. From 0.13.x, read the 0.14.0 section as well.

### Upgrading

- **No edit needed.**

Optional adoption, with ci-kit's kit-owned tagged-release files:

- **Any public application** (Movie first, in its wave-2 kit bump): set
  `"tagged_release": {"canary": {"auth": "app.main:auth"}}` in
  `.ci/app.json` and `"sign_in": {"refresh_cookie": "<its cookie name>"}` in
  `.ci/smoke.json` (Movie: `movieinator_refresh_token`). The release smoke then
  seeds the canary with `python -m inator_backend_kit.release_canary
  app.main:auth` and signs in with it before the image is published.
  `app.main:auth` is whatever name the application gives its
  `create_auth_bundle(...)` result.

### Added

- `python -m inator_backend_kit.release_canary <module>:<attribute>`, and
  `AuthBundle.release_canary` (a `ReleaseCanary`) behind it: seeds the
  release canary account from `RELEASE_CANARY_USERNAME` and
  `RELEASE_CANARY_PASSWORD` through the application's own auth wiring (user
  model, registration rules, `after_register_fn`, one unit of work), without
  an invite. Idempotent; refuses, untouched, an existing account the canary
  password does not sign in to; prints the user id and whether it was
  created, never a credential.
- `BackendDependencies.session_factory`: the session factory
  `create_backend_dependencies` was given (default `None` for dependencies
  assembled by hand, which then get no `release_canary`).

## 0.14.0 — 2026-10-02

A minor release on 0.x from the Movieinator audit of 10-02: stronger invite
codes with a global budget for wrong ones, an opt-in to end API tokens with
the sessions, and a faster rate limiter. Nothing an application calls
changes.

### Upgrading

- **No edit needed.** Checked by running Movieinator's backend suite
  (`origin/main`) against this release: 198 passed, as on 0.13.1.

What an upgrade changes without an edit:

- New invite codes are longer: `WI-7HX9-AS3K-M2QD` instead of `WI-7HX9-AS`.
  Codes already handed out still redeem. The invites list shows the longer
  code; the UI kit's `SignUpForm` placeholder still reads `WI-XXXX-XX` until
  an app passes `invite-placeholder` or the UI kit changes its default.
- After 25 wrong invite codes in 15 minutes, from any clients together,
  `POST /auth/register` with an invite answers 429 for everyone until the
  window moves on (see Added). To keep the old behaviour, pass
  `invite_failure_limit=None`.

Optional adoption:

- **Movieinator** (wave 2 of the audit fixes, once it is decided whether
  "Sign out everywhere" also ends API tokens):

  ```python
  auth = create_auth_bundle(
      # ...
      token_requires_password=True,
      token_revoked_on_revoke_all=True,  # if that is decided
  )
  ```

  together with the UI kit's matching copy option, so the dialogs stop
  saying that API tokens keep working.
- **Every app with API tokens** may set either option; they are independent.

### Added

- `create_auth_bundle(token_revoked_on_password_change=True)` and
  `create_auth_bundle(token_revoked_on_revoke_all=True)` (also on
  `AuthConfig`, with `token_model`): a successful `POST /auth/password`,
  respectively `POST /auth/revoke-all`, also deletes every API token of the
  user, in the same transaction as the session revocation and in every
  workspace (the statement scope is lifted for that delete). Both default to
  off, so tokens survive either action as before. Both need
  `browser_session`; the bundle refuses them without it (Movie audit A-P3-2,
  Money A-P2-1).
- `invite_failure_limit` / `invite_failure_window_seconds` on
  `create_auth_bundle` and `AuthConfig`: a budget for failed invite
  redemptions from all clients together, next to the per-client register
  limit, which a guesser with many addresses gets once per address. Default
  25 per 900 seconds (100 an hour); `None` or `0` turns it off. While it is
  spent, every registration with an invite gets 429 `Too many invalid invite
  codes. Try again later.` with `Retry-After`, before its code is looked up,
  valid codes included, so the answer is no oracle. Trade-off: whoever sends
  wrong codes can spend it on purpose and hold sign-ups off; keep the window
  short, which bounds that to minutes (Movie audit A-P3-1).

### Changed

- New invite codes carry 60 bits: twelve characters of the unambiguous
  32-letter alphabet in three groups (`WI-XXXX-XXXX-XXXX`), up from six
  (30 bits). Redemption compares the stored code, so older codes keep
  working until they expire (Movie audit A-P3-1).
- `POST /auth/register` strips whitespace around `invite_code` and
  upper-cases a code with the shape of a kit-generated one
  (`WI-XXXX-XX`, `WI-XXXX-XXXX-XXXX`, any case), so a paste with a trailing
  space or a code retyped in lower case redeems instead of spending the
  shared budget. Other codes, such as the mixed-case bootstrap invite, still
  match their case exactly.
- `SlidingWindowRateLimiter` keeps its keys in last-accepted order, so a
  request from a new client no longer scans every bucket twice under the
  lock: at 4,096 live keys a new key cost about 545 µs and now about 0.9 µs,
  flat with the table size. Which key a full table evicts is unchanged: the
  one whose last accepted request is oldest.

## 0.13.1 — 2026-10-01

A patch: one fix, nothing to change in an application.

### Upgrading

- **No edit needed.**

### Fixed

- `HEAD /api/version` answered 405 while `HEAD` on `/api/health`,
  `/api/ready` and the SPA answered 200, so an uptime monitor probing the
  version endpoint saw it as down. `make_version_router` now answers `HEAD`
  with the `GET` status and headers (the server sends no body); the schema
  still lists only `GET`.

## 0.13.0 — 2026-10-01

A minor release on 0.x: one opt-in option, minting an API token with the
current password. Nothing an application already calls changes. From
0.11.x, read the 0.12.0 section as well: it has an Upgrading step.

### Upgrading

- **No edit needed**: the new option defaults to off.

Optional adoption:

- **Moneyinator** (first; its audit asked for it, A-P2-1, approved): set
  `create_auth_bundle(..., token_requires_password=True)` and,
  in the same change, pass `require-current-password` to the UI kit's
  `TokenSettingsPanel` (`@inator/ui-kit` 0.5.6 or later), then regenerate
  `docs/openapi.json` and the frontend types. The `POST /api/tokens` request
  body is then the component `_CreateTokenWithPasswordIn` (no longer
  `_CreateTokenIn`) with the required `currentPassword` (`current_password`
  is accepted too), so `ApiTokenCreate` in `frontend/src/api/client.ts` must
  point at `ApiSchemas['_CreateTokenWithPasswordIn']`. A backend with the
  option and a panel without the prop answers every create with 422.
- **Every app with API tokens** may do the same.

### Added

- `create_auth_bundle(token_requires_password=True)` /
  `TokensConfig(require_current_password=True)`: `POST /tokens` needs the
  current password. A wrong one answers 400 `current_password_invalid` with
  the message of `POST /auth/password`; every attempt spends the client's
  login budget (429 `token_create_rate_limited`, `Retry-After`); bcrypt runs
  through the shared `PasswordWorkLimiter` after the read transaction is
  released; a password changed while it is checked counts as wrong, an
  account deleted meanwhile gets 401. It needs a login limit: the bundle
  refuses the option with `login_rate_limit_per_minute` off, and
  `create_tokens_router` refuses it without `password_attempt_limiter`.
- `AuthConfig.login_limiter`: a prebuilt login limiter, which
  `create_auth_bundle` now shares between sign-in, the password change and
  token minting. Its limits are unchanged.

## 0.12.0 — 2026-10-01

A minor release on 0.x: auth hardening from the Moneyinator pre-release
audit, with one step for every application (`JWT_SECRET` of at least 32
bytes), and two opt-in migration tools. From 0.10.x, read the 0.11.0 section
as well.

### Upgrading

- **`JWT_SECRET` must hold at least 32 bytes**, or the app refuses to start
  (`security_config_from_env`). A secret from `openssl rand -hex 32` has 64.
  Check every place that sets one: production `.env`, CI, release gates,
  `Dockerfile` build stages that export OpenAPI, release-gate scripts and
  tests. Known short values on the default branches today: Cheatinator
  `Dockerfile.dev` (`openapi-export-only-secret`); Steaminator
  `backend/scripts/postgres_release_gate.py` and
  `backend/scripts/postgres_keyring_startup_regression.py`
  (`disposable-release-gate-only`, which its PostgreSQL release gate passes
  to the app it starts) and its test suite; the Dashinator, Fitnessinator,
  Healthinator and Mailinator test suites. Moneyinator, Movieinator,
  Netruninator and Todoinator have none.
- **API responses carry `Cache-Control: no-store`** under the API prefix,
  the kit's own 404/413 included, unless the route set its own
  `Cache-Control`. An app that wants a cacheable API response sets the
  header on that route; `setup_inator_app(api_cache_control=None)` turns the
  default off, another string replaces it.
- **`PATCH /auth/me` spends one request of the client's login budget**
  (`login_rate_limit_per_minute`), as the password change does. A client that
  saves the profile more than 30 times a minute gets 429.
- **Revoking another user's invite answers 404**, as an unknown code does,
  instead of 403. A client that told the two apart must stop.
- Nothing else needs an edit.

Optional adoption:

- **Moneyinator** (first; its audit asked for both): pass
  `readiness_checks=[runtime.schema_at_head_readiness_check()]` to
  `setup_inator_app`, with the `AlembicMigrationRuntime` its entrypoint
  builds, and set `MIGRATION_STATEMENT_LOCK_TIMEOUT_SECONDS` (for example
  `15`) in its deploy environment.
- **Every app** may do the same.

### Added

- `AlembicMigrationRuntime.schema_at_head_readiness_check()`: a
  `ReadinessCheck` that answers `schema_not_at_head` (503 on `/api/ready`)
  while `alembic_version` is not the image's head.
- `MigrationRuntimeConfig.statement_lock_timeout_seconds`
  (`MIGRATION_STATEMENT_LOCK_TIMEOUT_SECONDS`): a shorter `lock_timeout` for
  migration statements once the advisory lock is held. Unset, they keep the
  advisory-lock wait (300 s), as before.
- `setup_inator_app(api_cache_control=...)`, default `"no-store"`.

### Fixed

- Login with an unknown username runs one bcrypt verification against a
  dummy hash, so its response time no longer tells which usernames exist.
- `PATCH /auth/me` could list registered emails and usernames (409 versus
  200) at any speed; it is now rate-limited like login.
- Revoking another user's invite no longer confirms that the code exists.
- A `JWT_SECRET` short enough to brute-force offline from one token is
  refused at start.

## 0.11.0 — 2026-10-01

A minor release on 0.x: three opt-in isolation tools, a fail-closed option
for the workspace statement scope and two test helpers. Nothing an
application already calls changes. From 0.9.x, read the 0.10.0 section as
well.

### Upgrading

- **No edit needed** for any application: `require_workspace` defaults to
  off, and `inator_backend_kit.workspace_testing` does nothing until a test
  imports it. `clear_audit_context` now also removes the new
  `declare_all_workspaces` declaration, which no existing session carries.

Optional adoption:

- **Moneyinator** (first; its audit asked for all three): install the scope
  with `install_workspace_statement_scope(models=Base,
  require_workspace=True)` and fix each `UnscopedWorkspaceStatementError`
  the suite raises. Tests that call use cases with a session they never
  bound bind it as the request dependency does; `scripts/repair_fx_rates.py`,
  which reads every workspace's `Transaction`, declares it with
  `declare_all_workspaces(db, reason=...)` or `include_all_workspaces=True`
  on its statements. Add a `find_unscoped_workspace_tables(Base,
  global_tables={...})` test that declares the kit's membership and token
  tables and `release_canary_identities` with their reasons, and a
  `run_cross_workspace_probes` test with a two-workspace fixture whose B
  holds a twin of every entity. Keep the manual `workspace_id` filters, and
  the membership filter in `_resolve_user`, as the second layer: the scope
  does not cover memberships.
- **Any app on the statement scope** (Steaminator) may turn on
  `require_workspace` the same way; its jobs that set a workspace without
  an actor are already scoped, every other unbound statement raises.
- **Any app with workspaces** may add both test helpers without the scope:
  the probe runner tests the HTTP surface whatever filters the reads.

### Added

- `install_workspace_statement_scope(..., require_workspace=True)` (and
  `make_workspace_statement_scope`): in a session with no workspace, an ORM
  statement the scope would filter raises `UnscopedWorkspaceStatementError`
  instead of running unfiltered: statements on an owned entity the ORM
  resolves (`select(Model)`, `select(Model.column)`, `.exists()` on such a
  select, subqueries and aliases of them, `session.get`, lazy loads, bulk
  `update()`/`delete()`). A bare Core `exists()` or column expression that
  names no ORM entity is not seen, bound or unbound, as before. Statements
  on models outside the scope run as before. A deliberate cross-workspace
  read sets `include_all_workspaces=True` on the statement or calls
  `declare_all_workspaces(session, reason=...)` (`ALL_WORKSPACES_INFO_KEY`),
  which needs a reason and refuses a bound session.
- `inator_backend_kit.workspace_testing.find_unscoped_workspace_tables`:
  every table with a workspace column must be mapped only by the owned
  mixin or be declared global with a reason; Core tables without a model
  and stale declarations are reported.
- `inator_backend_kit.workspace_testing.run_cross_workspace_probes` with
  `asgi_probe_client`, `ProbeRequest`, `ProbeResponse` and
  `CrossWorkspaceProbeReport`: walks the OpenAPI document and calls every
  id-taking route as workspace A with B's ids. B's id must be
  indistinguishable from one that never existed (and refused where the
  route needs it), lists and reports must carry no B marker, B's reads must
  be unchanged by A's probes, and every id route must be probed or excluded
  with a reason. Ids in a JSON request body count: a body field named in
  `foreign_ids` is probed (alone, with `own_ids`), and a body field ending
  in `_id` that is named nowhere fails. `BodyVariants` gives a route
  several bodies (an expense and a transfer), each probed with the ids it
  carries. Every write is sent once more with A's own ids and must succeed
  (a write without own ids is reported), so a request the app rejects
  anyway cannot pass as a refusal. `RouteIds` gives one route its own ids
  for a name that means another entity there. Non-GET routes with no id
  are listed in the report's `unprobed`. Run against Moneyinator's API
  with typed fixtures it is clean, and it reports a removed `workspace_id`
  predicate in the transaction read or in the parent-category check.

## 0.10.0 — 2026-09-30

A minor release on 0.x: one new, opt-in audit-guard option, and the guard's
documented `workspace_id` immutability now also checked on deleted rows in
every session. From 0.8.x, read the 0.9.0 section as well.

### Upgrading

- **The audit guard refuses a changed `workspace_id` on a deleted row in
  every session.** It already refused it on a changed row everywhere, but on
  a deleted row only in a scoped session (a request, or with the option
  below). This is a consistency fix, not a new protection: a session the
  guard does not scope checks no deleted row at all, so it can still delete
  another workspace's row directly. Holding a background job's deletes to its
  workspace takes `scope_actorless_sessions` (backend-kit#41). Only code that
  changes `workspace_id` and then deletes the row is affected, which the
  guard's documented immutability already forbade.
- **Nothing else changes** until an application sets the new option below.

Optional adoption (backend-kit#41):

- **Steaminator:** add `scope_actorless_sessions=True` to the
  `WorkspaceAuditConfig` in `db/audit.py` and delete its own
  `_keep_background_rows_in_their_workspace` listener with the
  `event.listen` that installs it; its `workspace_scope` sessions then get
  the same rules from the kit.
- **Any app** whose background jobs set `session.info[WORKSPACE_ID_INFO_KEY]`
  without an actor may turn it on to hold them to that workspace. Its
  `prepare_row`/`validate_row` hooks then also run for those sessions, with
  `AuditRowContext.actor_id` `None`.

### Added

- `WorkspaceAuditConfig(scope_actorless_sessions=True)`: a session with a
  workspace and no actor is held to its workspace as a request session is,
  without actor stamping. A new row with no workspace takes the session's,
  before the parent rules or the single-workspace fallback are consulted; a
  new, changed or deleted row in another workspace is refused; with
  `follow_foreign_keys`, so is a new or changed row whose parents are in
  another workspace. Without the option such a session keeps the unbound
  parent rules, which gave its new rows their parents' workspace and let it
  write another workspace's rows.

### Fixed

- The guard checks `workspace_id` immutability on deleted rows in every
  session, not only in a scoped one, so the documented invariant holds for
  deletes too. It does not stop an unscoped session deleting another
  workspace's row (see Upgrading).

## 0.9.0 — 2026-09-30

A minor release on 0.x: encrypted application secrets are new, opt-in API
with their own `secrets` extra, and nothing an application already calls
changes. From 0.7.x, read the 0.8.0 section as well.

### Upgrading

- **No edit needed** for any application: the secret-storage modules do
  nothing until an application imports them, and `cryptography` comes only
  with the new `secrets` extra.

Optional adoption (audit H-kits §8 #1: four copies of AES-GCM secret
storage). Steaminator and Mailinator adopt **without a data migration**: with
the configuration below the kit reads every envelope they stored and writes
new ones in the same format. Keep the prefix and `lookup_key` exactly as
given; any other value makes the stored secrets unreadable.

- **Steaminator:** depend on `inator-backend-kit[secrets]` and build
  `STORAGE = SecretStorageFormat("steaminator:enc:v1:", lookup_key=True)` and
  `KEYRING = KeyringFile(keyring_path, STORAGE)`, where `keyring_path` is the
  existing function `configure_keyring_file` feeds. `get_keyring` becomes
  `KEYRING.load`; `proxy_lookup_digest(value)` becomes
  `KEYRING.load().lookup_digest(value, domain="steaminator:proxy-url:v1")`.
  `db/secret_types.EncryptedText` becomes a subclass of the kit's that passes
  `keyring=KEYRING.load` (README), so models stay unchanged. In
  `db/secret_migration.py`, `transform_secret_rows`, `verify_keyring_sample`
  and `lock_secret_tables` come from the kit with a `check_cell` carrying the
  proxy `url_digest` rule (set it on legacy cells, compare it otherwise, and
  skip it while `"url_digest" not in cell.table.c`, as the sample does
  today), and column maps become `{table: {column: purpose}}`
  (`encrypted_columns(Base.metadata)`; the `a3b4c5d6e7f8` migration's list
  maps each column to `"table.column"`). In `scripts/secret_storage.py`,
  `ensure_database_keyring(..., STORAGE, encryption_revision="a3b4c5d6e7f8",
  verify=...)`, `verify_database_keyring` as `encryption_revision_reached` plus
  `verify_keyring_sample`, and `run_secret_storage_command` for `add-key`,
  `reencrypt` and `verify` replace the local code; `init` stays a local
  action calling `initialize_keyring_file(path, STORAGE)`. Differences to
  expect: a keyring document with an unknown or duplicate field, or a
  non-integer `version`, is now refused (the files Steaminator writes have
  none); `encrypt` refuses a non-string value or an empty purpose with
  `SecretStorageError`; the mode error says "0600 or 0400" (both were
  already accepted).
- **Mailinator:** the same with
  `SecretStorageFormat("mailinator:enc:v1:")` (no lookup key) and
  `KeyringFile(keyring_path_from_env, STORAGE)`, which reads
  `DATA_ENCRYPTION_KEYRING_FILE` with Mailinator's default and blank check;
  `clear_keyring_cache` becomes `KEYRING.reset`.
  `ensure_database_keyring(..., encryption_revision="0004_encrypted_mail_secrets",
  verify=verify_secret_storage, version_table=os.environ.get(
  "ALEMBIC_VERSION_TABLE", "alembic_version"))`. The `accounts.extra_data`
  JSON check becomes a `check_cell`; `EncryptedJSON` and
  `verify_application_secret_storage` stay in the app (list `EncryptedJSON`
  in `encrypted_columns(..., types=...)` or subclass the kit's type).
  Nothing in its keyring parsing changes.

### Added

- `inator_backend_kit.secret_storage` (`secrets` extra): `SecretStorageFormat`
  (envelope prefix, optional lookup key, associated-data hook, default
  `header_and_purpose`), `Keyring` (`encrypt`, `decrypt`, `is_active`,
  `lookup_digest`, `with_new_active_key`, `from_document`, `document`,
  `generate`), `read_keyring` with the private-file checks both apps apply,
  `initialize_keyring_file`, `add_keyring_key`, `write_keyring_file`,
  `keyring_file_lock`, `KeyringFile` and `keyring_path_from_env`. Every
  failure is a value-free `SecretStorageError`.
- `inator_backend_kit.secret_columns`: `EncryptedText(purpose, keyring=...)`,
  `encrypted_columns`, `transform_secret_rows` with a per-cell `check_cell`
  hook, `verify_keyring_sample`, `lock_secret_tables`,
  `encryption_revision_reached`, `ensure_database_keyring` and
  `run_secret_storage_command`. The PostgreSQL module runs in the
  release-gate job.

## 0.8.0 — 2026-09-30

A minor release on 0.x. The package now ships a `py.typed` marker, so an
application that type-checks against the kit can see new errors; the
workspace statement scope and the audit guard's parent rules are new and
off until an application turns them on. From 0.6.x, read the 0.7.0
section as well; from 0.5.x, 0.6.0 too.

### Upgrading

- **An application that runs mypy (or another type checker) against the kit
  may see new type errors.** The package now carries a PEP 561 `py.typed`
  marker, so type checkers read the kit's annotations instead of treating it
  as untyped: kit names stop being `Any`, and a call that passes the wrong
  type to the kit is now reported. By the kit's convention a change that can
  fail a consumer's checks is a minor, not a patch. In the fleet only
  Steaminator runs mypy, and it already reads the kit's sources through a
  `follow_untyped_imports = true` override. On its default branch (kit
  0.4.0), dropping that override gives 108 errors without the marker and none
  with it (356 files).
- Steaminator can delete the `inator_backend_kit` `[[tool.mypy.overrides]]`
  block in `backend/pyproject.toml` once it is on a release with the marker.
- **Nothing else is required.** The statement scope and the guard's parent
  rules are off until an application turns them on; the eight applications
  on `install_workspace_audit_guard` keep today's behaviour.

Optional adoption:

- **Steaminator** (the one app not on the kit guard, audit H-kits §8 #2):
  replace the listeners in `db/audit.py` with
  `install_workspace_statement_scope(models=Base)` and
  `install_workspace_audit_guard(config=WorkspaceAuditConfig(
  follow_foreign_keys=True, single_workspace_fallback=True))`, keeping
  its `include_all_workspaces` call sites unchanged. Its own scope misses
  aliases (see below), so the switch also closes that.
- **Any other app** may add the statement scope for its
  `WorkspaceOwnedMixin` models, and `follow_foreign_keys` where a
  child table has no composite `(id, workspace_id)` foreign key. Models
  with deliberately global `NULL`-workspace rows (healthinator,
  fitnessinator) must keep those rows out of the scope, since the
  criterion is `workspace_id = <workspace>`.

### Added

- `install_workspace_statement_scope(session_type=Session, *, models,
  config=DEFAULT_WORKSPACE_AUDIT_CONFIG, owned_mixin=None)`, with
  `make_workspace_statement_scope` and `remove_workspace_statement_scope`:
  a `do_orm_execute` listener that gives every ORM SELECT, UPDATE and
  DELETE of a session with a bound workspace the criterion
  `<model>.workspace_id = <workspace>` for each mapped `WorkspaceOwnedMixin`
  model, aliases, joins, eager and lazy relationship loads and bulk
  `update()`/`delete()` included. `INCLUDE_ALL_WORKSPACES_OPTION`
  (`include_all_workspaces=True`) lifts it for one statement; a session
  with no workspace gets no criteria. Extracted from Steaminator's
  `db/audit.py`, with its concrete (non-lambda) criteria that a
  Nuitka-compiled backend needs, and one fix: the criteria are built per
  entity. Steaminator's form rendered invalid SQL on an explicit join to an
  `aliased()` model and did not filter the alias of a self-join.
- `WorkspaceAuditConfig(follow_foreign_keys=True)`: the guard refuses a new
  or updated row whose parents (loaded many-to-one relationships, then
  foreign keys looked up in pending rows and the database) sit in another
  workspace, and a row written with no request context takes the one
  workspace its parents share; parents in two workspaces are refused.
  `single_workspace_fallback=True` gives such a row without parents the
  only workspace. Both default to off. From Steaminator's `db/audit.py`,
  except that deleted rows are not checked and `allow_unscoped` rows stay
  global.
- `py.typed` (PEP 561) in the package. The CI wheel smoke fails if the
  installed wheel lacks it.

## 0.7.0 — 2026-09-29

A minor release on 0.x with three additions and no change to anything an
application already calls. From 0.5.x, read the 0.6.0 section as well
(request bodies are capped by default since then); from 0.4.x, 0.5.0 too.

### Upgrading

- **No edit needed** for any application: the outbound-target policy, the
  typed-ports rule and the OpenAPI error responses do nothing until an
  application calls them.

Optional adoption, per application:

- Check user-supplied proxy, webhook and mail-server URLs with
  `OutboundTargetPolicy` (mailinator's proxy URLs, audit A-P2-1).
  Steaminator's own `outbound_targets.py` is where the policy came from and
  can give way to it.
- Call `find_port_type_violations` from the architecture test instead of a
  local copy of the rule (healthinator, fitnessinator), or once a typed-ports
  rewrite reaches zero (mailinator).
- Publish `application_error_responses(...)` on routes whose clients branch
  on the status (mailinator's routes that Steaminator calls).

### Added

- `OutboundTargetPolicy`: refuses user-supplied URLs and hosts that point
  the backend at loopback, link-local, private, multicast, reserved or cloud
  metadata addresses (SSRF and internal port scans). It checks on write
  without DNS and again before the dial against every resolved address, with
  scheme and port allow-lists, `allow_private`, operator `allowed_networks` /
  `denied_networks` (`parse_networks`, `connected_ipv4_networks`) and
  `require_url` / `require_resolved_url` raising the app's own
  `InvalidInputError` code. Extracted from Steaminator's outbound-target
  policy; nothing uses it until an app opts in.
- `architecture_testing.find_port_type_violations(package,
  check_parameters=False)`: the typed-ports rule health and fitness kept as
  local tests. It reports every Protocol under `ports/` whose public method
  or property declares no return type, or whose result or attribute contains
  `object`, `Any` or a generic without parameters (`dict`, `Callable`,
  `type`, ...); aliases and `Callable` argument lists are resolved,
  and an unresolvable annotation is reported rather than raised. Opt-in: an
  app calls it from its own architecture test. On today's default branches
  it finds nothing in health, fitness and money and Mail's 33 `-> object`
  ports.
- `application_error_responses(catalog, *codes)`: a route's OpenAPI
  `responses=` built from the codes it can raise. Each status lists its
  codes and describes the body the catalog renders (canonical detail with a
  code enum, legacy string detail, or an undescribed custom detail). Codes
  mapped to 422 are left to FastAPI's validation-error entry; an unknown code
  raises `ValueError`. Until now every app published only 200 and 422, while
  clients such as Steaminator branch on 4xx versus 5xx.

## 0.6.0 — 2026-09-29

A minor release on 0.x: `setup_inator_app` now caps request bodies by
default, and `canonical_timezone_name` refuses a few names it used to
accept. Most applications upgrade with no edit; the exceptions are listed
below. From 0.4.x, read the 0.5.0 section as well; from 0.3.x, 0.4.0 too.

### Upgrading

- **Required for healthinator:** pass `request_body_limits=None` to
  `setup_inator_app(...)`. `setup_inator_app` now caps every request body at
  1 MiB, and the cap sits outside healthinator's own admission (64 MiB JSON
  imports, larger multipart document uploads), so without the argument those
  uploads get a 413. Checked on its real app: a 2.4 MB import answers 413
  without the argument and 401 (auth, as before) with it.
- **Recommended for mailinator:** mark `POST /api/proxies/bulk` with
  `@request_body_limit(2 * MiB)`. Its `proxies` string may hold 1,000,000
  characters, and with JSON escapes (`\r\n` per line) a full list can pass
  1 MiB.
- **No edit needed** for steaminator and moneyinator (they already pass
  `request_body_limits`), nor for cheatinator, dashinator, fitnessinator,
  movieinator, netruninator and todoinator: every body their tracked OpenAPI
  accepts is far below 1 MiB, none reads a raw body, and cheatinator's agent
  ingest is a websocket, which the cap does not touch (surveyed 2026-09-29).
  A route added later that takes more than 1 MiB needs
  `@request_body_limit(...)`.
- **Stored timezone names:** `localtime`, `posixrules`, `Factory` and names
  under `posix/` or `right/` are no longer valid IANA names. A persisted
  preference holding one now fails validation where it is read. Browsers
  never report these names, but an API client could have stored one; look
  before upgrading an application that persists timezone preferences.
- **Avatars:** `avatar_url` in `PATCH /auth/me` and registration must now be
  an `https` URL (or empty/`null` to clear). Stored values are not touched
  and are still returned. The request schema is unchanged.

Optional adoption, per application:

- Delete the local `browser_session_public_origin()` in movieinator,
  fitnessinator, mailinator, netruninator and todoinator, and call
  `browser_session_config_from_env(...)` without `default_public_origin`:
  the kit's refusal now names the variable and gives a working example.
  Their tests that match the app's own message text match the variable name
  instead.
- Type user-supplied instants and days with `BoundedDatetime` (naive means
  UTC), `BoundedAwareDatetime` or `BoundedDate` (movieinator `watched_at`
  and `watched_on`). The JSON schema is unchanged.
- Before a timezone name goes into SQL, load
  `await postgres_timezone_names(connection)` once and pass it as
  `canonical_timezone_name(value, known_names=...)` (movieinator's profile
  calendar, healthinator).

### Added

- `BoundedDatetime`, `BoundedAwareDatetime`, `BoundedDate`, with
  `require_bounded_datetime`, `require_bounded_date` and the bounds
  `BOUNDED_DATETIME_MIN`, `BOUNDED_DATETIME_MAX`, `BOUNDED_DATE_MIN`,
  `BOUNDED_DATE_MAX` (one day inside `datetime`'s range): user dates that
  convert to any UTC offset without `OverflowError`, so year-1 and
  year-9999 input is a 422 instead of a 500.
- `postgres_timezone_names(connection)` and
  `canonical_timezone_name(value, *, known_names=None)`: narrow a timezone
  name to what the database server knows (PostgreSQL 16.2 lacks
  `America/Coyhaique`). `NON_LOCATION_TIMEZONE_NAMES` lists the refused
  placeholder names.

### Changed

- `setup_inator_app(request_body_limits=...)` defaults to
  `RequestBodyLimits()` (1 MiB, 30 s idle timeout) instead of `None`; `None`
  now means "install no cap". Movieinator buffered, parsed and echoed a
  64 MiB anonymous login body.
- `canonical_timezone_name` and `IanaTimezoneName` refuse `localtime`,
  `posixrules`, `Factory` and the `posix/` and `right/` trees, which
  zoneinfo can load but which are not locations; PostgreSQL on its own
  tzdata rejects `localtime`, so `?time_zone=localtime` was a 500, and on the
  system tzdata (Debian images) it lists `localtime`, `posixrules` and
  `Factory` among its timezone names.
- A missing, padded or malformed `BROWSER_SESSION_PUBLIC_ORIGIN` fails with
  a message that names the variable and ends with a working example. Each
  old text is still contained in the new one.
- The profile `avatar_url` accepts only an absolute `https` URL without
  credentials, or an empty value; other members' browsers load it.
- A JSON `NaN` or `Infinity` in a request body is now pinned as a 422 (the
  0.5.0 validation handler already made it one; FastAPI's default answered
  500).

## 0.5.0 — 2026-09-29

It changes three answers every application gives: a 422 body, `HEAD` on the
SPA and the probe endpoints, and the version in the tracked OpenAPI export.
An application test can pin any of them, so by this file's convention the
release is a minor on 0.x, not a patch.

### Upgrading

Run the backend tests once with `APP_VERSION=9.9.9` set, the way a public
release job runs them, and fix what fails:

- A test that compares the exported OpenAPI with the served document
  (`json.loads(first) == app.openapi()` in dashinator, healthinator,
  netruninator, steaminator and todoinator `backend/tests/test_openapi_export.py`)
  now differs in `info.version` whenever a version is set. Compare the two
  with `info.version` left out, or compare the export with
  `canonical_openapi()` only.
- An exporter that pins `info.version` itself (moneyinator's
  `contract_openapi()` in `backend/scripts/export_openapi.py`) can pass
  `app.openapi` again; its output does not change.
- A test that compares a whole 422 `detail` from an application built with
  `setup_inator_app` must drop `input` and `ctx`. None does today:
  moneyinator's `backend/tests/test_transaction_feed.py:272` pins `input`,
  but on a bare `FastAPI()` it builds itself, so it keeps passing and no
  longer shows what production answers.
- An application that exports its contract with a static directory present
  (steaminator sets `STATIC_DIR` in `backend/scripts/export_openapi.py`)
  tracks the SPA fallback as `/{full_path}`. The fallback has left the
  schema, so regenerate `docs/openapi.json` and
  `frontend/src/api/generated/openapi.ts` with the shared `api-contracts
  generate` command in the same change as the bump, or ci-kit's contract
  check fails "OpenAPI document is stale". A train spec for that bump carries
  the two regenerated files.

The other applications' checked-in contracts do not change: they were
exported with the local marker and without the fallback already.

### Changed

- `serialize_openapi`, and so `export_openapi` and `openapi_export_main`,
  writes `info.version` as `0.0.0+local` whatever version the process
  resolved. A release job exports its tag's `APP_VERSION` while it runs the
  tests, so an app's `docs/openapi.json` snapshot test failed its public
  release before anything was published. The served `/openapi.json` keeps the
  real version.
- The SPA fallback answers `HEAD` as well as `GET`; `HEAD /` was 405 in every
  app. It no longer matches paths under the API prefix, so the API answers
  those alone: `HEAD` on a GET-only API route stays 405, and an unknown API
  path is 404 for every method (a `POST` used to get the fallback's 405). The
  fallback also left the served `/openapi.json`, where it appeared as
  `/{full_path}`. The kit's probe endpoints `/api/health` and `/api/ready`
  answer `HEAD` too, outside the schema. An application's own API routes
  still answer `GET` only, as FastAPI registers them, so `HEAD` on them stays
  405; that is deliberate, not an unfinished part of this change.
- `setup_inator_app` installs `http_errors.request_validation_error_handler`:
  a 422 lists each error's `type`, `loc` and `msg` and no longer echoes its
  `input` and `ctx`, so a rejected password or token does not come back in
  the response. `input` and `ctx` are optional in `HTTPValidationError`, so the
  contract holds; ui-kit reads only `msg`.

- `docs/release-gate-runner.md` records three traps found while moving
  moneyinator's gate onto the runner. An expected failure's reason must be
  the rendered message, because SQLAlchemy echoes a failed `DO` block with
  every message template in it. `state=` belongs on every expected failure
  whose migration rewrites rows before it refuses. The change that deletes
  the old script keeps `backend/scripts/postgres_release_gate.py`, the path
  ci-kit's fleet inventory names by default and its nightly audit reads. That
  audit also needs a rollback-fixture marker in the file. Since ci-kit #118,
  a runner `Expect(Upgrade|Downgrade|Entrypoint)Failure` step without
  `revision_after` counts as one.
- `docs/application-architecture.md`: a loop over a high-rate event stream
  opens a database session only for the events that need one. Each checkout
  pays a pre-ping round trip, and netruninator's certstream consumer, which
  opened one per frame, dropped 11–44% of the feed.

## 0.4.0 — 2026-09-28

It adds API and tightens one existing check. The check can now fail a
startup that passed before, so by this file's convention the release is a
minor on 0.x, not a patch.

### Upgrading

Check one thing: every trigger an application passes in
`required_postgresql_triggers` must be enabled on the production database.
`MetadataSchemaContract` now rejects a disabled or replica-only required
trigger, so migration preflight and startup fail where they used to pass. Look
before upgrading:

```sql
SELECT c.relname, t.tgname, t.tgenabled
FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
WHERE NOT t.tgisinternal AND t.tgenabled NOT IN ('O', 'A');
```

A trigger listed there that the application requires has to be enabled again
(`ALTER TABLE … ENABLE TRIGGER …`) in a migration. Nothing else changes for a
plain list of `(table, trigger)` pairs.

Optional: Steaminator can pass `workspace_guard_triggers(...)` into its
contract, so production checks the guards its CI gate checks today. Apps
that keep references inside the workspace with composite `(id,
workspace_id)` foreign keys instead of reference triggers (dash, money,
health) can derive only their immutable guards with `reference_call=None`
and their own `immutable_name`/`immutable_call`; compare the derived map
with their migrations before switching.

### Added

- `required_postgresql_triggers` also accepts a mapping from `(table, trigger)`
  to `(event, call[, options])` (`PostgresTriggerDefinition`). All three are
  compared exactly with `pg_get_triggerdef`; `options` is the level and any
  `WHEN` or other clause and defaults to `FOR EACH ROW`, so a statement-level
  or `WHEN (false)` copy of a row guard fails. `None` requires the trigger
  without checking its definition.
- `workspace_guard_triggers(metadata, *, immutable_call, reference_call,
  exclude=())`: the workspace-guard trigger map derived from metadata. Every
  table with `workspace_id` gets the immutable-workspace guard, and every
  foreign key to another such table gets the reference guard. On Steaminator's
  metadata it matches its release gate's `_workspace_guards` exactly.
  `reference_call=None` derives only the immutable guards.

### Changed

- A required PostgreSQL trigger must be enabled (`tgenabled` `O` or `A`). The
  error names each miss as missing, disabled, wrong event, wrong level or
  condition, or wrong function,
  and its text changed from "Head schema is missing required PostgreSQL
  triggers" to "Head schema has invalid required PostgreSQL triggers".

## 0.3.1 — 2026-09-28

A patch release on 0.x: it only adds API. An application that upgrades and
changes nothing behaves exactly as on 0.3.0.

### Upgrading

Nothing is required. Optional, for the applications that carry a local copy:

- Steaminator and Cheatinator can replace `security/tokens.py` with
  `hash_secret`, `generate_secret`, `require_pepper` and `pepper_from_env`.
  The stored hashes stay valid, so no credential is re-issued.
- Steaminator can drop its `connect` hook in `db/session.py` and pass its
  timeouts to `EngineConfig` instead.

### Added

- `hash_secret`, `generate_secret`, `require_pepper`, `MIN_PEPPER_LENGTH` and
  `pepper_from_env(name)`: peppered HMAC-SHA256 for stored bearer secrets.
  The hashes match Steaminator's and Cheatinator's local `security/tokens.py`
  byte for byte, so both can delete their copy without re-issuing a
  credential. `pepper_from_env` refuses a missing pepper or one under 32
  characters, and never falls back to another variable. `hash_token` is
  unchanged. Nothing changes for an application that does not call them.
- `EngineConfig(statement_timeout_seconds=…,
  idle_in_transaction_session_timeout_seconds=…)`: on PostgreSQL every new
  pooled connection gets `statement_timeout` and
  `idle_in_transaction_session_timeout`, set in autocommit so a rolled-back
  first transaction cannot undo them. Both default to `None`, which leaves the
  server's setting, so an application that does not pass them sees no change;
  SQLite ignores them. Steaminator's local `connect` hook in `db/session.py`
  can go: it runs its `SET`s inside the connection's first transaction, so a
  rollback of that transaction drops them for the life of the connection.

## 0.3.0 — 2026-09-27

A minor release on 0.x: it removes the legacy body-refresh mode (see
Removed), which breaks the four applications that still name its argument.
Applications on 0.2.7 or earlier also cross the 0.2.8 and 0.2.9 changes
below; earlier releases are described in their commit messages.

### Upgrading

Every application, from any 0.2.x:

- **Required** for dashinator, fitnessinator, movieinator and todoinator:
  delete `allow_legacy_body_refresh=False` from the
  `browser_session_config_from_env(...)` call. Left in, startup fails with
  `TypeError: ... unexpected keyword argument 'allow_legacy_body_refresh'`.
  No other application passes it.
- **Comes with the upgrade:** every browser-session application serves
  `POST /api/auth/password` through `auth_router`, with nothing to mount.
  An application whose `.ci/smoke.json` declares `api.tagged_operations`
  (moneyinator today) must add `"POST /api/auth/password"` to its `auth`
  list, or deploy smoke fails on an unlisted operation. It is a
  bearer-protected POST like `/auth/revoke-all`: not public, no
  `operation_security_schemes` override, not a required operation. The
  frontend adds `PasswordSettingsPanel` with `usePasswordChange({ api })`
  from `@inator/ui-kit` 0.3.0 to its settings page.

From 0.2.7 or earlier (dashinator 0.2.5, fitnessinator 0.2.6, mailinator,
movieinator, netruninator and todoinator 0.2.3):

- **Required** (0.2.8): pass `browser_session_model=` the model named by
  `BrowserSessionConfig.session_model` to `create_backend_dependencies(...)`.
  Browser-session access tokens are bound to their session, and
  `create_auth_bundle` refuses at startup a JWT dependency that does not
  check it: `ValueError: dependencies.get_jwt_user does not check access
  tokens against the browser session ...`.
- **Required** (0.2.8): the browser-session public origin comes from the
  deployment. An application that passes no `default_public_origin` fails
  at startup without `BROWSER_SESSION_PUBLIC_ORIGIN`. The six applications
  above pass one.
- 0.2.8: access tokens default to ten minutes (`SecurityConfig` and
  `JWT_ACCESS_TTL_MIN`). A deployment that sets `JWT_ACCESS_TTL_MIN` keeps
  its value; the six applications' `.env.example` sets 60. A tab holding a
  token issued before the upgrade gets one 401, one cookie refresh and a
  retry, without signing in again.
- 0.2.9: invites default to a seven-day expiry, may last at most 30 days
  (`"never"` included is refused with 400 `Invites can last at most 30
  days`), and a creator holds at most five unused codes (the sixth POST gets
  409). Adjust through `create_auth_bundle(invite_default_expires_in=...,
  invite_max_expires_in=..., invite_max_unused_per_user=...)`; `None` lifts
  a limit. Wiring refuses at startup an invite model without `expires_at`,
  `created_by_user_id` or `used_at`; `InviteCodeMixin` has them. The six
  applications pin ui-kit 0.2.9 or 0.2.21, whose `GenerateInviteModal`
  still offers `never`: move to ui-kit 0.2.23 or later (0.3.0 for the
  password panel), or pass `invite_max_expires_in=None`.

Opt-in, from 0.2.10 and 0.2.11 (an application that wires nothing behaves
as before):

- Request-body caps through
  `setup_inator_app(..., request_body_limits=RequestBodyLimits())`: 1 MiB
  default, per-route `@request_body_limit`, 413 past the cap, 400 on a
  malformed `Content-Length`, 408 when the client stalls.
- `DiskSpaceGuard(directory, disk_reserve_bytes_from_env())` in front of a
  file store: writes answer 507 `insufficient_storage` (register
  `INSUFFICIENT_STORAGE` in the error catalog) and its `readiness_check`
  makes `/api/ready` answer 503 with a reason while free space is below
  `DISK_RESERVE_BYTES` (plain bytes, 512 MiB by default). The 507 covers
  HTTP routes only; socket and background writers catch
  `InsufficientStorageError` themselves.

### Added

- Password change (D14): in browser-session mode `auth_router` serves
  `POST /auth/password` with `{"current_password", "new_password"}`, a
  bearer access token and a trusted `Origin`. It verifies the current
  password, applies the registration policy, and on success (204) stores the
  new hash and, in the same transaction, revokes every other browser session
  of the user; the calling session keeps working and API tokens stay.
  Refusals use the kit's `{"detail": {"code", "message"}}` shape, with codes
  exported from `inator_backend_kit.auth`: 400 `current_password_invalid`
  (wrong current password, or replaced meanwhile — a 400, not a 401, so the
  ui-kit client does not take it for an expired session), 403
  `password_change_requires_browser_session` (e.g. an `X-API-Token`), 422
  `password_policy_violation` (`params: {min_length, max_bytes}`), 429
  `password_change_rate_limited` with `Retry-After` (every attempt spends
  the client's login rate-limit budget). A session revoked while bcrypt runs
  gets 401 and nothing is written. Login now re-checks the verified hash in
  the transaction that creates the session, so a sign-in that verified the
  old password while a change committed gets 401; it does not bump
  `updated_at`. The stateless token pair gets no such route. See README
  "Password change".
- PostgreSQL release-gate runner (`inator_backend_kit.postgres_release_gate`,
  also exported from the package). `PostgresReleaseGate` runs declared
  `ReleaseScenario`s, one disposable database each, built on
  `PostgresReleaseHarness`. It provides `release_gate_harness()` for the
  standard `DATABASE_URL` release server, `ReleaseRevisions` (head, previous
  head, revisions anchored by migration file name, order checks), and the
  steps `Upgrade`, `Downgrade`, `CheckMigrations`, `RunEntrypoint`,
  `AssertRevision`, `ExpectUpgradeFailure`, `ExpectDowngradeFailure`,
  `ExpectEntrypointFailure`, `ExpectRejected`, `ExpectCheckFailure`,
  `SameSchemaAs` and `Step` for app-owned fixtures and assertions. Expected
  failures fail closed: they need a stated reason, and afterwards the
  revision and schema signature must be unchanged. Additive: every existing
  name, including `PostgresReleaseHarness`, is unchanged. Apps move one at a
  time with the old script kept beside the new one; see
  `docs/release-gate-runner.md`.
- CI job `postgres-release-gate` runs the kit's PostgreSQL-only tests, the
  runner's real-server suite (`tests/test_postgres_release_gate_postgres.py`)
  and the unused-invite cap under parallel POSTs
  (`tests/test_invite_creation_postgres.py`), against PostgreSQL 17 and 18
  service containers, and fails if any test is skipped or either module runs
  none; the required `release-ready` check depends on it. `psycopg2-binary`
  and `asyncpg` join the `test` extra. No change to the installed package.

### Removed

- `BrowserSessionConfig(allow_legacy_body_refresh=...)`, the transition mode
  from the stateless token pair to browser sessions. In that mode every login
  also returned a session-less refresh token, and `POST /auth/refresh` turned
  such a token sent in the body into a new session. A token issued before
  `POST /auth/revoke-all` could therefore start a session after it (and one
  issued before a password change could too, which is why `/auth/password`
  was not mounted in that mode). In browser-session mode `/auth/refresh` now
  reads only the refresh cookie: a body refresh token is refused with 401
  `Missing refresh token`, as it already was without the mode, and login,
  register and refresh return only `{"access_token": ...}`.
  `POST /auth/password` is mounted for every browser-session configuration.
  No Inator application enabled the mode. What an application must change:
  delete the argument if it passes it. dashinator, fitnessinator,
  movieinator and todoinator pass `allow_legacy_body_refresh=False` to
  `browser_session_config_from_env`; with the argument left in, startup fails
  with `TypeError: ... unexpected keyword argument 'allow_legacy_body_refresh'`.
  The stateless token pair
  (`browser_session=None`) keeps its JSON refresh token.
