# Changelog

Releases before this file existed are described in their
`release: prepare backend kit <version>` commit messages.

## Unreleased

### Added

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
