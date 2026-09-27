# Changelog

Releases before this file existed are described in their
`release: prepare backend kit <version>` commit messages.

## 0.3.0 — 2026-09-27

A minor release on 0.x: it removes the legacy body-refresh mode (see
Removed), which breaks the four applications that still name its argument.

### Upgrading from 0.2.x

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
- **Opt-in, from 0.2.10 and 0.2.11** (an application that wires nothing
  behaves as before): request-body caps through
  `setup_inator_app(..., request_body_limits=RequestBodyLimits())` — 1 MiB
  default, per-route `@request_body_limit`, 413 past the cap, 400 on a
  malformed `Content-Length`, 408 when the client stalls; and
  `DiskSpaceGuard(directory, disk_reserve_bytes_from_env())` in front of a
  file store — writes answer 507 `insufficient_storage` (register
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
  Nothing else changes for them. The stateless token pair
  (`browser_session=None`) keeps its JSON refresh token.
