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
