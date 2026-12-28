# Equipment

`inator_backend_kit.equipment` is the shared backend of an application's
Equipment page: devices it reaches through installed **providers** (plugins).
The kit owns the provider contract, the settings form each provider
declares, the checks on submitted settings, secret handling, connection
tests, live state and the HTTP routes. The application owns its table, its
migration, its scoping and authorization, and the device runtime that talks
to hardware. ui-kit's v2 `Equipment*` components are built against this
contract (`@inator/ui-kit/v2`, docs/equipment.md there).

It was generalised from fitnessinator3000's equipment integrations
(`fitnessinator_integrations`) so that fitnessinator3000 and cookinator3000
serve the same page from the same code. Fitness-specific parts (BLE
transports, `MotorSafetyPolicy`, treadmill telemetry) stay in that
application; the extension points below are where they plug in.

## Status: provisional

This is a shared feature module, like `workspaces` (application-architecture.md
§ Kit-owned versus app-owned). Until fitnessinator3000 runs its equipment
page on it with its own tests passing, the API is provisional: its first
consumer may still change it in a minor release, named under **Changed** in
the changelog. cookinator3000 adopts it after fitnessinator3000.

## Wiring

```python
from inator_backend_kit.equipment import (
    EquipmentRecordMixin,
    EquipmentRouterConfig,
    EquipmentStateHub,
    ProviderRegistry,
    create_equipment_router,
    equipment_unit_of_work_factory,
)


class Equipment(Base, EquipmentRecordMixin, WorkspaceOwnedMixin):
    __tablename__ = "equipment"
    __equipment_secrets_type__ = EncryptedText("equipment.secrets", keyring=KeyringFile.load)


providers = ProviderRegistry.from_entry_points("cookinator.equipment")
hub = EquipmentStateHub()          # the device runtime publishes here


def equipment_units_of_work(context: Operation, db: Session):
    # A fresh unit of work per command or query, over the request's session.
    return equipment_unit_of_work_factory(db, Equipment, scope={"workspace_id": context.workspace_id})


api.include_router(
    create_equipment_router(
        EquipmentRouterConfig(
            registry=providers,
            get_unit_of_work=equipment_units_of_work,
            stream_recheck=stream_access_recheck,   # AccessRecheck | None, see sse.event_stream
            state=hub,
            read_dependencies=[require_member],
            write_dependencies=[require_member],
            may_change_secrets=is_workspace_owner,  # optional, default: everyone
            on_change=runtime.equipment_changed,    # reconnect devices
        )
    )
)
install_application_error_handler(app, catalog=APP_CATALOG)
```

The equipment routes render their own refusals from `EQUIPMENT_ERROR_CATALOG`
(`EquipmentErrorRoute`); the application's catalog needs no entry for them.

Each application keeps its own table and Alembic migration. The reference
`EquipmentRecordMixin` has `id` (UUIDv7), `provider_id`, `name`, `notes`,
`config` (JSON, the non-secret settings), `secrets` (a JSON object in one
text column, of `__equipment_secrets_type__`: plain `Text` unless the
application sets `EncryptedText`), `created_at`, `updated_at`. Any other
`EquipmentUnitOfWork` (a `UnitOfWork` with an `equipment` repository
implementing `EquipmentRepository`) works the same.

### Transactions

Each command owns one transaction: create, update and delete enter a fresh
unit of work, write, build the answer, then commit; `on_change` runs after
the commit. An answer that cannot be built rolls the write back. An update
reads the row `for_update` (`FOR NO KEY UPDATE` until its commit: updates
wait for each other, a row referencing it can still be inserted), so an update
computed from that read cannot write over a concurrent one: a rename by a
member without secret rights while the owner rotates the key keeps the new
key. The repository flushes and never commits. A query (list, get,
diagnostics, a test's read of stored settings) leaves its unit of work
without committing, so no transaction is open while a device is reached.

## Providers

A provider is an object with a `manifest`. An entry point in the
application's group (the application chooses the name) names the provider,
or a class or factory that builds one without arguments.

```python
COFFEE = ProviderManifest(
    id="delonghi.ecam",                 # stored with the equipment; never change it
    label="DeLonghi ECAM (ESPHome)",
    description="An ESPHome bridge on the machine's service port.",
    kind="coffee machine",              # a client picks an icon by it
    capabilities=frozenset({"brew", "telemetry"}),
    fields=(
        ConfigField("host", "Address", required=True, placeholder="coffee.local"),
        ConfigField("port", "Port", type=FieldType.INTEGER, default=6053, minimum=1, maximum=65535),
        ConfigField("api_key", "API encryption key", secret=True, required=True,
                    help="From the device's YAML (api: encryption: key)"),
    ),
    stale_after_seconds=60,
    extensions={},                      # published as is, for the application's own client
)
```

Optional hooks, found by name:

| Hook | When | Contract |
| --- | --- | --- |
| `validate_config(config, *, previous)` | create, update, draft test | Gets the settings after the kit's checks, secrets included; `previous` is the stored configuration on an update. Returns the configuration to store. Raises `EquipmentConfigError(message, fields={key: message})`; a `ValueError`/`TypeError` becomes one without fields. |
| `redact_config(config)` | every answer | Gets the non-secret settings (secret fields are already gone); returns what a client may see. For `extra_config` providers that carry something private. A hook that raises shows no settings (fail closed). |
| `async test_connection(config)` | both test routes | Reaches the device and returns a `ConnectionTestResult(ok, message, state=None, details={})`. An exception is a failed test (`ok: false`), a timeout (`test_timeout_seconds`, 15 s) too. Declared `test_connection(config, *, equipment_id=None)` (by that name; `**kwargs` does not count), it is also told which stored equipment it tests: the id on `POST /{id}/test` and on a draft test naming equipment of the same provider, None otherwise (so the application can refuse to disturb a device its runtime is using). |

Everything else on a provider (a device runtime, transports, motor safety
limits) is the application's; the kit never calls it.

A provider that dials an address from its settings applies the
application's network policy before it connects (`outbound_targets`, or the
check the application installs on it): the kit does not know which
addresses a device may have. Equipment usually lives on the local network,
so the kit itself refuses none.

### Extension points for an application

- `ProviderManifest.extensions`: any JSON, answered under `extensions` in
  the manifest route (fitnessinator: lifecycle, discovery, transports).
- `ProviderManifest.extra_config`: keys outside `fields` are accepted and
  handed to `validate_config` unchecked (nested transport settings). The
  application's client renders those itself.
- `EquipmentStateSource`: a database-backed state/event source instead of
  the in-memory hub.
- `on_change`: the runtime hears every stored create, update and delete,
  with the record (secrets included, server-side only).
- `EquipmentService`: the same operations without HTTP (a CLI, a job).

## Settings: `ConfigField`

| Property | Meaning |
| --- | --- |
| `key` | lowercase identifier; the key in `config` |
| `label`, `help`, `placeholder` | form text |
| `type` | `string` (one line), `text` (several), `integer`, `number`, `boolean`, `select` |
| `required` | must have a value after defaults and stored secrets |
| `secret` | text only; never answered, stored apart, kept when left blank |
| `default` | fills a setting the request left out; never on a secret |
| `options` | `select` only: `[{value, label}]` |
| `minimum`, `maximum` | numbers |
| `max_length` | text; default 255 (`string`), 4000 (`text`) |

The kit checks, per field: type (`"6053"` is not an integer), one line for
`string`, bounds, option membership, required, unknown keys (unless
`extra_config`). Text is trimmed; blank text is "not given". All refusals come
together in one answer.

### Secrets

- No route answers a secret value: not in `config`, not in an error, a test
  result, a state, a diagnostic event or a stream frame. Answers list
  `stored_secrets` (keys that have a stored value).
- Secret settings are left out of `config` by key. Every other setting and
  every text a provider or the runtime wrote passes `scrub_secrets` with the
  equipment's stored secrets (and, while validating or testing, the
  submitted ones): a camera URL with its password in it, or a provider that
  quotes its configuration in a message, is answered with `••••••` in its
  place. Keys are masked only inside what a provider wrote (metrics, facts,
  event data, test details), never the answer's own.
- The edit form is filled from `config` and a PUT replaces the settings, so
  an update (and a draft test of saved equipment) puts back the stored value
  of every setting sent exactly as it was answered with a mask in it: saving
  the form of a camera whose user name equals its password keeps the user
  name. A setting edited around the mask is stored as sent.
- Log lines carry equipment ids, provider ids and exception type names,
  never a message or a configuration.
- A secret an update replaces or removes is no longer stored, so the
  stored secrets alone would not mask it, yet the runtime may quote it while
  it switches keys or later (a call that started on the old key). So,
  inside the update's transaction, before its answer is built and before
  the commit, the kit hands it to the state source's
  `retire_secrets(id, values)`, which remembers it until `forget`
  (`retired_secrets(id)`). Retired values are secrets too (a removed key
  is not necessarily revoked): a source that persists them stores them like
  the stored ones, encrypted at rest (`EncryptedText`), scoped to the
  equipment, deleted on `forget`, never logged; the hub keeps them in
  memory. Every answer masks the secrets read at that
  moment together with the retired ones in one pass, so a new key that
  contains an old one is masked whole. A source that fails to remember
  loses that device's state and events (`forget`): fail closed.
- Update: a secret field left out, `null`, blank or sent back as `••••••`
  keeps the stored value;
  a new value replaces it; `clear_secrets: ["key"]` removes it (a required
  secret cannot be removed; a value and a removal of the same key together
  are refused).
- `may_change_secrets` (a dependency answering bool): when it answers
  false, the caller may not set or remove a secret, and may not change the
  settings of equipment that has stored secrets (that would point the
  stored key at another device) nor test stored secrets against other
  settings. Name and notes stay editable.

## HTTP contract

Prefix `/equipment` by default. `{id}` is a UUID. Errors use the canonical
body `{"detail": {"code", "message", "params"?}}`, rendered by the routes from
`EQUIPMENT_ERROR_CATALOG`.

| Method and path | Body | Answer |
| --- | --- | --- |
| `GET /equipment/providers` | | `ProviderManifest[]` |
| `GET /equipment` | | `Equipment[]` |
| `POST /equipment` | `{provider_id, name, notes?, config}` | 201 `Equipment` |
| `GET /equipment/{id}` | | `Equipment` |
| `PUT /equipment/{id}` | `{name, notes?, config, clear_secrets?}` | `Equipment` |
| `DELETE /equipment/{id}` | | 204 |
| `POST /equipment/test` | `{provider_id, config, equipment_id?, clear_secrets?}` | `ConnectionTest` |
| `POST /equipment/{id}/test` | | `ConnectionTest` (also published to the state source) |
| `GET /equipment/{id}/diagnostics?after=&limit=` | | `Diagnostics` |
| `GET /equipment/{id}/diagnostics/events?after=&limit=` | | SSE, event `diagnostics`, data `Diagnostics` |
| `GET /equipment/status/events` | | SSE, event `status`, data `{items: [{id, state}]}` |

`read_dependencies` guard every route; `write_dependencies` also guard
create, update, delete and both tests; `test_dependencies` guard the two
tests alone, after the others (a rate limit, since a test connects to a
device). The provider of stored equipment cannot change (create new equipment
instead).

```text
ProviderManifest {
  id, label, description, kind,
  fields: ConfigField[],            # {key, label, type, help, required, secret, default,
                                    #  options: [{value, label}], placeholder, minimum, maximum, max_length}
  capabilities: string[], can_test: bool, extra_config: bool,
  stale_after_seconds: number, extensions: object
}

Equipment {
  id, provider_id, provider_label|null, provider_available: bool, kind|null,
  name, notes|null,
  config: object,                   # non-secret settings, redacted by the provider
  stored_secrets: string[],         # keys of secret settings that have a value
  capabilities: string[], can_test: bool,
  state: State, created_at, updated_at
}

State {
  status: string,                   # the word shown: "online", "brewing", "unknown", "unavailable"
  health: "ok" | "warning" | "error" | "unknown",
  detail: string|null, metrics: {key: scalar}, facts: {label: string},
  updated_at|null, stale: bool      # stale: older than the manifest's stale_after_seconds
}

ConnectionTest { ok: bool, message, details: {key: scalar}, state: State|null, checked_at }

Diagnostics {
  equipment_id, name, provider_id, provider_label|null, state: State,
  freshness: {state: "live"|"stale"|"never", last_update_at, age_seconds, stale_after_seconds},
  events: DiagnosticEvent[],        # newest first
  latest_event_id: string|null      # pass as ?after= to resume
}

DiagnosticEvent { id, at, kind, summary, level: "info"|"warning"|"error",
                  direction: "in"|"out"|"internal", data: object|null, raw_hex: string|null }
```

Error codes (`EQUIPMENT_ERROR_CATALOG`):

| Code | Status | When |
| --- | --- | --- |
| `equipment.not_found` | 404 | no such equipment in the caller's scope |
| `equipment.provider_unknown` | 400 | create or draft test names a provider that is not installed |
| `equipment.provider_unavailable` | 409 | update or test of equipment whose provider is gone |
| `equipment.config_invalid` | 400 | settings refused; `detail.fields` is `{key: message}`, `detail.params.field` the first |
| `equipment.test_unsupported` | 400 | the provider has no `test_connection` |
| `equipment.secret_forbidden` | 403 | `may_change_secrets` answered false (above) |

Equipment whose provider is no longer installed is still listed, with
`provider_available: false` and state `unavailable`; it can be deleted.

### Streams

Both streams use `sse.event_stream`: the application's `stream_recheck`
runs every `stream_recheck_seconds` (a failed one sends `revoked` and ends
the stream), a comment line keeps it open, `stream_max_age_seconds` ends it
so the client reopens through the dependencies.

- `diagnostics/events`: the first frame is the newest `limit` events (after
  `after` when given); every later frame carries the current state and
  freshness and only the events not yet sent on this stream. A frame is
  sent when the source reports a change and every
  `stream_refresh_seconds` (10 s) so freshness ages. Missing equipment
  answers 404 before the stream starts; equipment deleted while it is open
  ends the stream.
- `status/events`: a frame with every device of the caller's and its state
  whenever one of them changes (and when a state turns stale). Equipment
  added or deleted while it is open appears or goes in the next frame.

Each frame re-reads the equipment (one scoped read per frame, after the
state it carries) and is scrubbed with its secrets as they are then, plus
every secret the stream has read before: a key changed while a page is open
is masked in the next frame, and the key it replaced stays masked (for a
reader that opens later, through `retired_secrets`).

## Live state: `EquipmentStateHub`

The application's runtime publishes; the routes read.

```python
hub.publish(equipment_id, EquipmentState(status="brewing", health=Health.OK,
                                         detail="Cappuccino", metrics={"progress": 40},
                                         facts={"Firmware": "1.1.0"}))
hub.record_event(equipment_id, kind="frame", summary="State ready", direction="in", raw_hex="d00775")
```

It keeps the last state and the newest `max_events` (200) events per
device, in memory; event ids carry the hub's start, so a client resuming
with an id from before a restart gets the whole feed. An application that
keeps evidence in its database implements `EquipmentStateSource` (`state`,
`events`, `wait_for_change`, `record_test`, `forget`, `retire_secrets`,
`retired_secrets`) instead; it keeps text as published, the routes mask it.
