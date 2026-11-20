# PostgreSQL release-gate runner

Every application has a `backend/scripts/postgres_release_gate.py`. It
rehearses the release migrations against disposable PostgreSQL databases
before an image ships. `PostgresReleaseHarness` already owns the database
boundary: which server, which credentials, which disposable names, and
cleanup. The runner in `inator_backend_kit.postgres_release_gate` owns what
each gate used to copy on top of it:

| concern | runner |
|---|---|
| harness from `DATABASE_URL` with the release credentials and hosts | `release_gate_harness(...)` |
| head, previous head, revisions anchored by migration file name, their order | `ReleaseRevisions` (`gate.revisions()`) |
| `alembic upgrade`/`downgrade`/`check` with the output kept on failure | `Upgrade`, `Downgrade`, `CheckMigrations` |
| `python -m scripts.entrypoint ...` bound to the scenario database | `RunEntrypoint` |
| several entrypoint copies started at once, all of which must succeed | `ConcurrentEntrypoints` |
| "the database is at revision X" | `AssertRevision` |
| a migration, downgrade or entrypoint that must fail | `ExpectUpgradeFailure`, `ExpectDowngradeFailure`, `ExpectEntrypointFailure` |
| transactional-rollback verification after that failure | built into the three steps above |
| a statement a constraint must reject | `ExpectRejected` |
| an application check that must notice a corrupted database | `ExpectCheckFailure` |
| fresh install and upgraded install end with the same schema | `SameSchemaAs` |

Fixtures and domain assertions stay in the application. They become `Step`s.

## What the runner guarantees

Every expectation fails closed:

- An expected failure needs a non-empty `reason`, a substring of the process
  output. A step that should fail but succeeds fails the gate, and so does a
  failure whose output lacks the reason, such as an import error or a typo in
  the fixture.
- After an expected failure, the database must be exactly as it was before the
  attempt: the same Alembic revision and the same schema signature. The
  signature covers every schema but the catalogs: schema and object
  privileges, relations (persistence such as UNLOGGED, row-level security,
  partition keys and bounds, storage options), columns (column privileges
  too), constraints (domain CHECKs included, and whether each is validated),
  indexes (and whether each is valid: a failed `CREATE INDEX CONCURRENTLY`
  leaves one that enforces nothing), triggers (and whether each is enabled),
  row-level security policies, view and materialized view queries,
  functions, enums, domains, sequences and installed extensions. It does not
  compare object ownership, comments, default privileges, column statistics
  and storage settings, tablespaces, publications and subscriptions, event
  triggers, roles themselves, or data (pass `state=` for data). A migration that commits part of its work outside the
  transaction fails the gate, and the error lists the leaked objects. Pass
  `state=` to compare application data as well. Use `revision_after=` only
  when a partial advance is the documented outcome (for example
  `transaction_per_migration`); the schema is then not compared.
- `ExpectRejected` needs the rejecting constraint or a reason. The statement
  runs in a transaction that is always rolled back, even when it succeeds.
- `DATABASE_URL` for subprocesses always names the scenario's validated
  disposable database; `RunEntrypoint(environment=...)` cannot override it.
- The plan is checked before any database is created: unique purposes, every
  purpose known to the harness policy, and `SameSchemaAs` naming an earlier
  scenario.
- The first failing step stops the gate. Its exception carries a note
  `Release gate step failed: [<purpose>] <step>`. The scenario databases are
  dropped in every case.

## Example

```python
import psycopg2
from inator_backend_kit import (
    AssertRevision, CheckMigrations, ExpectUpgradeFailure, PostgresReleaseGate,
    ReleaseScenario, SameSchemaAs, Step, Upgrade, release_gate_harness,
)

harness = release_gate_harness(
    backend_root=BACKEND_ROOT,
    namespace="fitness",
    purposes=("fresh", "previous", "rollback"),
    connection_factory=psycopg2.connect,
)
gate = PostgresReleaseGate(harness)
previous = gate.revisions().ancestor("0004_workout_integrity")

report = gate.run((
    ReleaseScenario("fresh", (
        Upgrade("head"), CheckMigrations(), AssertRevision("head"),
        Step("head schema and postflight", verify_head_schema),
    )),
    ReleaseScenario("previous", (
        Upgrade(previous), Upgrade("head"), Upgrade("head"),
        Step("head schema and postflight", verify_head_schema),
        SameSchemaAs("fresh"),
    )),
    ReleaseScenario("rollback", (
        Upgrade(previous),
        Step("take the head index name", install_conflicting_index),
        ExpectUpgradeFailure(
            reason='relation "ix_browser_sessions_current_jti_hash" already exists',
        ),
    )),
))
print(f"PostgreSQL release gate passed at {report.head}")
```

A `Step` action receives the database name. Build URLs through the harness
(`harness.database_url_for(database, drivername=...)`, `harness.dsn(database)`)
so that every connection stays inside the validated boundary.

The gate object also exposes each operation as a method, for example
`gate.upgrade(database, revision)`, `gate.expect_upgrade_failure(...)`,
`gate.assert_revision(...)`, `gate.schema_signature(...)` and
`gate.expect_rejected(...)`. A gate with a special lifecycle can use them
imperatively inside `harness.temporary_databases(...)`, for example one that
creates a migration role or builtin-locale databases through
`create_database=`. A custom step is any object with a `description` and
`run(gate, database, databases)`.

## Moving an application gate onto the runner

Do this one application at a time. The old script stays until the new one has
reproduced its results. That can be one change, when steps 5 and 6 are run
before it and recorded in its pull request: both gates against the same
server, all three kinds of break from step 6, the runner rejecting every
break, and the old gate, where it rejects one too, in the same scenario. A
break only the runner rejects is a gap it closes; record it, it does not hold
the change back. A break neither gate rejects is a finding in both, and the
change waits for it. The runner then takes the old path at once, as familyinator3000 #140
did (the old script is in the history, and CI runs the new one before the
merge). Without that record, keep the old script for a release, as step 7
says.

1. **Pin a kit that ships the runner.** Keep `postgres_release_gate.py`
   untouched and add `postgres_release_gate_runner.py` beside it. On the
   one-change path the two stand side by side only in the working tree for
   steps 5 and 6; the pull request replaces the old script in place.
2. **Keep the fixtures and assertions.** Move the app-owned functions (seeds,
   domain schema checks, lock-order and ASGI contracts) unchanged, or import
   them from the old script. Change only their signature to take the database
   name.
3. **Replace the scaffolding.** Map each copied helper to the runner:
   - harness construction, `_default_release_database_url`, `_sync_url`,
     `_dsn`, `_admin_dsn` → `release_gate_harness(...)` and the harness URL
     methods;
   - `_script`, `_linear_parent`, `_revision_for_filename_suffix`, the head
     and previous-head lookup, ordering checks → `ReleaseRevisions`;
   - `_run_alembic`, `_run_alembic_check`, `_run_entrypoint` → `Upgrade`,
     `Downgrade`, `CheckMigrations`, `RunEntrypoint`;
   - `_verify_parallel_migrations` (two `--migrate-only` processes started
     together on an empty database, both of which must succeed) →
     `ConcurrentEntrypoints(environment=...)` as the first step of the fresh
     scenario. Its arguments default to `("--migrate-only",)`: the copies
     must exit, and without the flag the kit entrypoint goes on to serve the
     application. The copies start at the same moment and each is killed
     after `timeout` seconds (180 by default); the error carries the output
     of every copy that failed or hung;
   - `_assert_head` → `AssertRevision`;
   - `_run_expected_*_failure` together with the "revision did not move,
     table is gone, fixture is still there" checks → `ExpectUpgradeFailure`
     (or the downgrade and entrypoint variants), with `state=` for data.
     Pass `state=` on every expected failure whose migration rewrites rows
     before it refuses, not only on the rollback fixture: the runner compares
     revision and schema by itself, so a data change committed from an
     `autocommit_block` before the failure passes without it. Moneyinator
     snapshots the rewritten tables with `row_to_json`;
   - `_expect_constraint_violation` → `ExpectRejected`;
   - `_verify_head_schema_rejected`-style canaries → `ExpectCheckFailure`;
   - trigger checks such as Steaminator's `_workspace_guards` →
     `workspace_guard_triggers(...)` (with `reference_call=None` for an app
     whose references are composite foreign keys) passed to
     `MetadataSchemaContract.build(required_postgresql_triggers=...)`. That
     contract is also the head validator, so the same triggers are then
     checked at every production preflight and startup, not only in the gate
     (README, "Head schema contract");
   - `_schema_signature` comparisons → `SameSchemaAs`. The kit signature
     covers at least every object an app signature compared on 2026-09-26,
     and it is stricter in places: column position, defaults and full
     constraint definitions, which mailinator and todoinator do not all
     compare. When `SameSchemaAs` reports a difference that the old
     comparison ignored, treat it as a finding. Either fix the migration
     path, or keep that one comparison as an app-owned `Step` and record
     why.
4. **Name the reason of every expected failure.** Old gates often accepted any
   non-zero exit. Take the reason from a real failing run, such as the
   PostgreSQL error or the preflight message, and keep it specific enough
   that an unrelated failure cannot match it. The reason is matched against
   the whole process output, and SQLAlchemy echoes the failed statement into
   it. For a preflight written as one `DO $$ … RAISE EXCEPTION … $$` block,
   the echo contains every message template in that block, so a template's
   bare text matches whichever of its checks failed. Use the message as
   PostgreSQL rendered it, with the placeholders filled in (moneyinator:
   `money invariant preflight: 1 wallet envelope(s) lack currency`). To prove
   a reason is specific, swap two messages in the migration: the gate must
   go red.
5. **Run both gates against the same server**
   (`DATABASE_URL=postgresql+asyncpg://postgres:release-gate@127.0.0.1:5432/postgres`).
   Both must pass on the current head.
   The harness accepts port 5432 or none; a second server on another port
   needs `release_gate_harness(..., allowed_ports=(5433,))`. Since 1.5.0
   `PostgresReleaseGate(harness)` refuses a scenario database that folds
   ASCII letters only (`require_unicode_case_folding` is True by default): on
   a server whose default locale is `C` the gate stops before its first step
   and names the locale, instead of failing in a later behaviour test.
   An application that uses `pg_trgm` adds `require_unicode_ctype=True`.
6. **Break the head migration on purpose and run both gates again.** Try a
   missing index, a failing statement, and a fixture that no longer collides.
   The runner must reject each break; where the old gate rejects it too,
   in the same scenario. Where the runner rejects and the old gate passes,
   the old gate had a gap. Record it in the pull request. A break neither
   rejects is a finding in both.
7. **Switch CI to the new script** only after steps 5 and 6, and only on a
   kit release whose own CI ran `tests/test_postgres_release_gate_postgres.py`
   against a PostgreSQL service. It does: the `postgres-release-gate` job in
   `.gitea/workflows/publish.yml` runs that module against PostgreSQL 18.4
   (production's major and the one every app's release gate pins), fails
   when any of its tests is skipped, and gates
   the required `release-ready` check and the publish job. Kit releases
   before that job lack this proof of the
   SQL behind the rollback check (the version-table read and the schema
   signature). Keep the old script for one release, then delete it in a
   separate change, unless the pull request that switches records steps 5
   and 6 (see above). The step that deletes it belongs to the plan from the
   start; it is not optional follow-up. In that change the runner script
   takes the old path, `backend/scripts/postgres_release_gate.py`, and the
   compose command goes back to `scripts.postgres_release_gate`. ci-kit's
   fleet inventory (`projects.yml`) names that path by default
   (`contracts.release_gate`). An application can override it with its own
   `release_gate` entry, as cheatinator3000 does with `.ci/release_gate.py`.
   The nightly fleet audit's `rollback_fixture` check reads the file at that
   path and fails in two cases. The first is that the file is missing or is
   not a regular file. A symlink counts as missing, so rename the runner
   (`git mv`) rather than linking the old name to it. The second is that the
   file carries no rollback-fixture marker. One marker kind is a match for
   ci-kit's `ROLLBACK_MARKER_RE`: the phrase `rollback fixture` or
   `transactional rollback`, or a `def _verify_rollback`,
   `def _verify_transactional_failure` or `def _verify_transactional_rollback`
   helper. Step 3 removes those helpers. Since ci-kit #118, a runner step
   counts too: a call to `ExpectUpgradeFailure`, `ExpectDowngradeFailure` or
   `ExpectEntrypointFailure` that leaves `revision_after` unset (absent or
   `None`) and passes no `*args` or `**options`, because each such step runs
   the rollback check. A gate with at least one such step needs no prose
   marker. A step that passes `revision_after` asserts a partial advance, so
   it is no marker, and a gate with nothing else fails. Only the step classes
   count. The imperative `gate.expect_*_failure(...)` methods run the
   same check but are not markers, so a gate built on them keeps a prose
   marker, such as a `# transactional rollback fixture` comment. The nightly
   audit runs ci-kit's default branch, not a pinned release, so this holds
   from its first run after #118 merged (03:17 UTC on 2026-09-29).
   Moneyinator did this in its #83.

## Running the kit's PostgreSQL tests

`tests/test_postgres_release_gate.py` drives the runner through its injected
seams and needs no server. `tests/test_postgres_release_gate_postgres.py` runs
against a real server named by `INATOR_KIT_RELEASE_GATE_DATABASE_URL` and is
skipped without it. The kit has one other PostgreSQL-only module,
`tests/test_invite_creation_postgres.py` (the unused-invite cap under parallel
POSTs, which needs row locks), skipped without
`INATOR_BACKEND_KIT_TEST_POSTGRES_URL`. The `package` job skips both, and the
`postgres-release-gate` job runs both against a PostgreSQL 18.4 service
container (production's major, pinned by every app's release gate),
failing when any
test is skipped or either module runs no test. psycopg2 and asyncpg are in the
locked `test` extra. To run them locally:

```bash
INATOR_KIT_RELEASE_GATE_DATABASE_URL=postgresql://postgres:release-gate@127.0.0.1:5432/postgres \
INATOR_BACKEND_KIT_TEST_POSTGRES_URL=postgresql+asyncpg://postgres:release-gate@127.0.0.1:5432/postgres \
  uv run --extra test pytest tests/test_postgres_release_gate_postgres.py \
    tests/test_invite_creation_postgres.py
```
