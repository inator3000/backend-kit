"""The equipment routes, driven as a client drives them.

A coffee-machine provider with a secret API key stands in for any device.
The rules pinned here are the contract in docs/equipment.md: a secret never
comes back (in an answer, a stream frame or a log line), a secret left out
of an update is kept, settings are refused per field, and the live status
and diagnostics streams follow what the runtime publishes.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from inator_backend_kit.equipment import (
    EQUIPMENT_ERROR_CATALOG,
    ConfigField,
    ConnectionTestResult,
    EquipmentChange,
    EquipmentConfigError,
    EquipmentContent,
    EquipmentRecord,
    EquipmentRouterConfig,
    EquipmentState,
    EquipmentStateHub,
    FieldOption,
    FieldType,
    Health,
    ProviderManifest,
    ProviderRegistry,
    create_equipment_router,
)
from inator_backend_kit.http_errors import install_application_error_handler
from inator_backend_kit.ids import uuid7
from inator_backend_kit.testing import asgi_client

API_KEY = "s3cr3t-api-key-0451"
NEW_KEY = "rotated-key-9876"

COFFEE = ProviderManifest(
    id="delonghi.ecam",
    label="DeLonghi ECAM (ESPHome)",
    description="An ESPHome bridge on the machine's service port.",
    kind="coffee machine",
    capabilities=frozenset({"brew", "telemetry"}),
    fields=(
        ConfigField("host", "Address", required=True, placeholder="coffee.local"),
        ConfigField("port", "Port", type=FieldType.INTEGER, default=6053, minimum=1, maximum=65535),
        ConfigField("api_key", "API encryption key", secret=True, required=True),
        ConfigField(
            "cup",
            "Default cup",
            type=FieldType.SELECT,
            default="mug",
            options=(FieldOption("espresso", "Espresso"), FieldOption("mug", "Mug")),
        ),
        ConfigField("auto_off", "Turn off when idle", type=FieldType.BOOLEAN, default=False),
    ),
    stale_after_seconds=60,
    extensions={"brew_limits": True},
)


class CoffeeProvider:
    manifest = COFFEE

    def __init__(self) -> None:
        self.tested_with: list[dict[str, Any]] = []
        self.validated_previous: list[Mapping[str, Any] | None] = []
        self.answer: str = "Connected"

    def validate_config(
        self, config: Mapping[str, Any], *, previous: Mapping[str, Any] | None
    ) -> Mapping[str, Any]:
        self.validated_previous.append(previous)
        if config["host"] == "bad.example":
            # A careless provider quotes the configuration it refuses.
            raise ValueError(f"cannot reach {config['host']} with key {config['api_key']}")
        if config["host"] == "field.example":
            raise EquipmentConfigError(
                "Check the address", fields={"host": f"no device answers {config['api_key']}"}
            )
        return {**config, "host": config["host"].lower()}

    async def test_connection(self, config: Mapping[str, Any]) -> ConnectionTestResult:
        self.tested_with.append(dict(config))
        if config["host"] == "boom.example":
            raise RuntimeError(f"handshake failed for key {config['api_key']}")
        if config["host"] == "slow.example":
            await asyncio.sleep(5)
        return ConnectionTestResult(
            ok=True,
            message=f"{self.answer} using {config['api_key']}",
            state=EquipmentState(status="ready", health=Health.OK, metrics={"cups": 12}),
            details={"firmware": "1.4"},
        )


class ManualProvider:
    """No hooks: settings checked by the kit alone, no connection test."""

    manifest = ProviderManifest(id="manual", label="Manual equipment", kind="device")


class MemoryStore:
    """The committed rows."""

    def __init__(self) -> None:
        self.rows: dict[UUID, EquipmentRecord] = {}


class MemoryRepository:
    """Reads the store through this unit of work's own uncommitted writes."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store
        self.pending: dict[UUID, EquipmentRecord | None] = {}

    def _rows(self) -> dict[UUID, EquipmentRecord]:
        rows = {**self.store.rows, **self.pending}
        return {key: value for key, value in rows.items() if value is not None}

    async def list_equipment(self) -> Sequence[EquipmentRecord]:
        return list(self._rows().values())

    async def get_equipment(
        self, equipment_id: UUID, *, for_update: bool = False
    ) -> EquipmentRecord | None:
        return self._rows().get(equipment_id)

    async def add_equipment(self, content: EquipmentContent) -> EquipmentRecord:
        record = EquipmentRecord(
            id=uuid7(),
            provider_id=content.provider_id,
            name=content.name,
            notes=content.notes,
            config=dict(content.config),
            secrets=dict(content.secrets),
        )
        self.pending[record.id] = record
        return record

    async def replace_equipment(
        self, equipment_id: UUID, content: EquipmentContent
    ) -> EquipmentRecord | None:
        current = self._rows().get(equipment_id)
        if current is None:
            return None
        record = replace(
            current,
            name=content.name,
            notes=content.notes,
            config=dict(content.config),
            secrets=dict(content.secrets),
        )
        self.pending[equipment_id] = record
        return record

    async def delete_equipment(self, equipment_id: UUID) -> bool:
        if equipment_id not in self._rows():
            return False
        self.pending[equipment_id] = None
        return True


class MemoryUnitOfWork:
    def __init__(self, store: MemoryStore) -> None:
        self.equipment = MemoryRepository(store)

    async def __aenter__(self) -> MemoryUnitOfWork:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self.equipment.pending.clear()

    async def commit(self) -> None:
        for key, value in self.equipment.pending.items():
            if value is None:
                self.equipment.store.rows.pop(key, None)
            else:
                self.equipment.store.rows[key] = value
        self.equipment.pending.clear()

    async def rollback(self) -> None:
        self.equipment.pending.clear()


class Harness:
    def __init__(self, *, may_change_secrets: bool = True, **settings: Any) -> None:
        self.provider = CoffeeProvider()
        self.registry = ProviderRegistry([self.provider, ManualProvider()])
        self.store = MemoryStore()
        self.hub = EquipmentStateHub()
        self.changes: list[EquipmentChange] = []
        self.may_change_secrets = may_change_secrets
        # The runtime's work on a change (reconnecting with a new key).
        self.runtime: Callable[[EquipmentChange], Awaitable[None]] | None = None

        async def on_change(change: EquipmentChange) -> None:
            self.changes.append(change)
            if self.runtime is not None:
                await self.runtime(change)

        app = FastAPI()
        install_application_error_handler(app, catalog=EQUIPMENT_ERROR_CATALOG)
        app.include_router(
            create_equipment_router(
                EquipmentRouterConfig(
                    registry=self.registry,
                    get_unit_of_work=lambda: lambda: MemoryUnitOfWork(self.store),
                    stream_recheck=lambda: None,
                    state=self.hub,
                    may_change_secrets=lambda: self.may_change_secrets,
                    on_change=on_change,
                    test_timeout_seconds=0.5,
                    stream_refresh_seconds=0.05,
                    **settings,
                ),
                prefix="/api/equipment",
            )
        )
        self.app = app

    def client(self) -> httpx.AsyncClient:
        return asgi_client(self.app)


def coffee(**config: Any) -> dict[str, Any]:
    return {
        "provider_id": "delonghi.ecam",
        "name": "Eletta",
        "config": {"host": "Coffee.local", "api_key": API_KEY, **config},
    }


def assert_no_secret(value: Any, *secrets: str) -> None:
    text = value if isinstance(value, str) else json.dumps(value)
    for secret in secrets or (API_KEY, NEW_KEY):
        assert secret not in text


@pytest.fixture
def harness() -> Harness:
    return Harness()


@pytest.mark.asyncio
async def test_manifests_describe_the_settings_form(harness: Harness) -> None:
    async with harness.client() as client:
        answer = await client.get("/api/equipment/providers")

    assert answer.status_code == 200
    coffee_manifest, manual = answer.json()
    assert coffee_manifest["id"] == "delonghi.ecam"
    assert coffee_manifest["kind"] == "coffee machine"
    assert coffee_manifest["capabilities"] == ["brew", "telemetry"]
    assert coffee_manifest["can_test"] is True
    assert coffee_manifest["extensions"] == {"brew_limits": True}
    fields = {field["key"]: field for field in coffee_manifest["fields"]}
    assert fields["api_key"]["secret"] is True and fields["api_key"]["required"] is True
    assert fields["host"]["secret"] is False and fields["host"]["placeholder"] == "coffee.local"
    assert fields["port"]["default"] == 6053 and fields["port"]["maximum"] == 65535
    assert fields["cup"]["options"] == [
        {"value": "espresso", "label": "Espresso"},
        {"value": "mug", "label": "Mug"},
    ]
    assert manual["can_test"] is False and manual["fields"] == []


@pytest.mark.asyncio
async def test_a_created_secret_is_stored_but_never_answered(harness: Harness) -> None:
    async with harness.client() as client:
        created = await client.post("/api/equipment", json=coffee())
        listed = await client.get("/api/equipment")
        one = await client.get(f"/api/equipment/{created.json()['id']}")

    assert created.status_code == 201
    body = created.json()
    assert body["config"] == {"host": "coffee.local", "port": 6053, "cup": "mug", "auto_off": False}
    assert body["stored_secrets"] == ["api_key"]
    assert body["provider_label"] == "DeLonghi ECAM (ESPHome)"
    assert body["state"]["status"] == "unknown"
    for answer in (created, listed, one):
        assert_no_secret(answer.text)
    (stored,) = harness.store.rows.values()
    assert stored.secrets == {"api_key": API_KEY}
    assert "api_key" not in stored.config
    assert harness.changes[0].kind == "created" and harness.changes[0].record == stored


@pytest.mark.asyncio
@pytest.mark.parametrize("left_out", [{}, {"api_key": ""}, {"api_key": None}, {"api_key": "  "}])
async def test_an_update_that_leaves_a_secret_out_or_blank_keeps_it(
    harness: Harness, left_out: dict[str, Any]
) -> None:
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        updated = await client.put(
            f"/api/equipment/{created['id']}",
            json={"name": "Kitchen", "config": {"host": "kitchen.local", **left_out}},
        )

    assert updated.status_code == 200, updated.text
    assert updated.json()["stored_secrets"] == ["api_key"]
    stored = harness.store.rows[UUID(created["id"])]
    assert stored.secrets == {"api_key": API_KEY}
    assert stored.config["host"] == "kitchen.local"
    assert stored.name == "Kitchen"
    # The provider saw the stored configuration it is replacing, secret included.
    assert harness.provider.validated_previous[-1]["api_key"] == API_KEY


@pytest.mark.asyncio
async def test_an_update_with_a_new_secret_replaces_it(harness: Harness) -> None:
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        updated = await client.put(
            f"/api/equipment/{created['id']}",
            json={"name": "Eletta", "config": {"host": "coffee.local", "api_key": NEW_KEY}},
        )

    assert updated.status_code == 200
    assert_no_secret(updated.text)
    assert harness.store.rows[UUID(created["id"])].secrets == {"api_key": NEW_KEY}


@pytest.mark.asyncio
async def test_clear_secrets_removes_an_optional_secret_and_refuses_a_required_one() -> None:
    harness = Harness()
    optional = ProviderManifest(
        id="optional.key",
        label="Optional key",
        fields=(
            ConfigField("host", "Address"),
            ConfigField("unlock_key", "Unlock key", secret=True),
        ),
    )

    class OptionalKeyProvider:
        manifest = optional

    harness.registry.register(OptionalKeyProvider())
    async with harness.client() as client:
        with_key = (
            await client.post(
                "/api/equipment",
                json={"provider_id": "optional.key", "name": "T", "config": {"unlock_key": "abc123"}},
            )
        ).json()
        cleared = await client.put(
            f"/api/equipment/{with_key['id']}",
            json={"name": "T", "config": {}, "clear_secrets": ["unlock_key"]},
        )
        coffee_machine = (await client.post("/api/equipment", json=coffee())).json()
        refused = await client.put(
            f"/api/equipment/{coffee_machine['id']}",
            json={"name": "Eletta", "config": {"host": "coffee.local"}, "clear_secrets": ["api_key"]},
        )
        both = await client.put(
            f"/api/equipment/{coffee_machine['id']}",
            json={
                "name": "Eletta",
                "config": {"host": "coffee.local", "api_key": NEW_KEY},
                "clear_secrets": ["api_key"],
            },
        )
        not_secret = await client.put(
            f"/api/equipment/{coffee_machine['id']}",
            json={"name": "Eletta", "config": {"host": "coffee.local"}, "clear_secrets": ["host"]},
        )

    assert cleared.status_code == 200 and cleared.json()["stored_secrets"] == []
    assert harness.store.rows[UUID(with_key["id"])].secrets == {}
    assert refused.status_code == 400
    assert refused.json()["detail"]["code"] == "equipment.config_invalid"
    assert refused.json()["detail"]["fields"] == {"api_key": "Required"}
    assert both.json()["detail"]["fields"] == {
        "api_key": "Enter a new value or remove the stored one, not both"
    }
    assert not_secret.json()["detail"]["fields"] == {"host": "Only a secret setting can be removed"}
    # Nothing refused was stored.
    assert harness.store.rows[UUID(coffee_machine["id"])].secrets == {"api_key": API_KEY}


@pytest.mark.asyncio
async def test_settings_are_refused_per_field(harness: Harness) -> None:
    async with harness.client() as client:
        answer = await client.post(
            "/api/equipment",
            json={
                "provider_id": "delonghi.ecam",
                "name": "Eletta",
                "config": {
                    "port": 70000,
                    "cup": "bucket",
                    "auto_off": "yes",
                    "colour": "red",
                },
            },
        )
        wrong_type = await client.post("/api/equipment", json=coffee(port="6053"))
        two_lines = await client.post("/api/equipment", json=coffee(host="a\nb"))

    assert answer.status_code == 400
    detail = answer.json()["detail"]
    assert detail["code"] == "equipment.config_invalid"
    assert detail["fields"] == {
        "host": "Required",
        "api_key": "Required",
        "port": "Must be at most 65535",
        "cup": "Choose one of the options",
        "auto_off": "Must be on or off",
        "colour": "Not a setting of this provider",
    }
    assert wrong_type.json()["detail"]["fields"] == {"port": "Must be a whole number"}
    assert two_lines.json()["detail"]["fields"] == {"host": "Must be one line of text"}
    assert harness.store.rows == {}


@pytest.mark.asyncio
async def test_a_provider_refusal_is_answered_without_the_secret_it_quoted(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with harness.client() as client:
        plain = await client.post("/api/equipment", json=coffee(host="bad.example"))
        per_field = await client.post("/api/equipment", json=coffee(host="field.example"))

    assert plain.status_code == 400
    assert plain.json()["detail"]["message"] == "cannot reach bad.example with key ••••••"
    assert per_field.json()["detail"]["message"] == "Check the address"
    assert per_field.json()["detail"]["fields"] == {"host": "no device answers ••••••"}
    assert_no_secret(plain.text)
    assert_no_secret(per_field.text)
    assert_no_secret(caplog.text)


@pytest.mark.asyncio
async def test_an_unknown_provider_and_missing_equipment_are_refused(harness: Harness) -> None:
    missing = uuid7()
    async with harness.client() as client:
        unknown = await client.post(
            "/api/equipment", json={"provider_id": "nope", "name": "X", "config": {}}
        )
        got = await client.get(f"/api/equipment/{missing}")
        put = await client.put(f"/api/equipment/{missing}", json={"name": "X", "config": {}})
        deleted = await client.delete(f"/api/equipment/{missing}")
        tested = await client.post(f"/api/equipment/{missing}/test")
        diagnostics = await client.get(f"/api/equipment/{missing}/diagnostics")
        stream = await client.get(f"/api/equipment/{missing}/diagnostics/events")

    assert unknown.status_code == 400
    assert unknown.json()["detail"]["code"] == "equipment.provider_unknown"
    for answer in (got, put, deleted, tested, diagnostics, stream):
        assert answer.status_code == 404
        assert answer.json()["detail"]["code"] == "equipment.not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/equipment/test", "/api/equipment/{id}/test"])
async def test_a_limit_for_connection_tests_leaves_the_other_writes_alone(path: str) -> None:
    checked: list[str] = []

    def writer() -> None:
        checked.append("writer")

    def limit() -> None:
        checked.append("limit")
        raise HTTPException(status_code=429, detail="Too many connection tests")

    harness = Harness(write_dependencies=[writer], test_dependencies=[limit])
    async with harness.client() as client:
        created = await client.post("/api/equipment", json=coffee())
        assert created.status_code == 201
        assert checked == ["writer"]
        equipment_id = created.json()["id"]
        checked.clear()

        refused = await client.post(path.format(id=equipment_id), json=coffee())
        assert refused.status_code == 429
        assert checked == ["writer", "limit"]

        checked.clear()
        assert (await client.get("/api/equipment")).status_code == 200
        assert checked == []
        renamed = {"name": "Kitchen", "config": {"host": "coffee.local"}}
        updated = await client.put(f"/api/equipment/{equipment_id}", json=renamed)
        assert updated.status_code == 200
        assert checked == ["writer"]
        assert (await client.delete(f"/api/equipment/{equipment_id}")).status_code == 204
        assert checked == ["writer", "writer"]


@pytest.mark.asyncio
async def test_a_connection_test_answers_and_publishes_without_the_secret(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        tested = await client.post(f"/api/equipment/{created['id']}/test")
        listed = await client.get("/api/equipment")
        diagnostics = await client.get(f"/api/equipment/{created['id']}/diagnostics")

    assert tested.status_code == 200
    result = tested.json()
    assert result["ok"] is True
    assert result["message"] == "Connected using ••••••"
    assert result["details"] == {"firmware": "1.4"}
    assert result["state"]["status"] == "ready"
    # The provider was given the stored secret to connect with.
    assert harness.provider.tested_with[-1]["api_key"] == API_KEY
    (item,) = listed.json()
    assert item["state"]["status"] == "ready" and item["state"]["health"] == "ok"
    assert item["state"]["stale"] is False
    feed = diagnostics.json()["events"]
    assert feed[0]["kind"] == "connection_test"
    assert feed[0]["summary"] == "Connected using ••••••"
    for text in (tested.text, listed.text, diagnostics.text, caplog.text):
        assert_no_secret(text)


@pytest.mark.asyncio
async def test_a_failed_or_silent_device_is_a_failed_test_not_an_error(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with harness.client() as client:
        boom = await client.post(
            "/api/equipment/test",
            json={"provider_id": "delonghi.ecam", "config": {"host": "boom.example", "api_key": API_KEY}},
        )
        slow = await client.post(
            "/api/equipment/test",
            json={"provider_id": "delonghi.ecam", "config": {"host": "slow.example", "api_key": API_KEY}},
        )
        manual = await client.post("/api/equipment/test", json={"provider_id": "manual"})

    assert boom.status_code == 200
    assert boom.json()["ok"] is False
    assert boom.json()["message"] == "handshake failed for key ••••••"
    assert slow.json() == {
        **slow.json(),
        "ok": False,
        "message": "The device did not answer within 0.5 s",
    }
    assert manual.status_code == 400
    assert manual.json()["detail"]["code"] == "equipment.test_unsupported"
    assert "RuntimeError" in caplog.text
    assert_no_secret(boom.text)
    assert_no_secret(caplog.text)


@pytest.mark.asyncio
async def test_a_draft_test_of_saved_equipment_uses_the_stored_secret(harness: Harness) -> None:
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        tested = await client.post(
            "/api/equipment/test",
            json={
                "provider_id": "delonghi.ecam",
                "equipment_id": created["id"],
                "config": {"host": "coffee.local", "api_key": ""},
            },
        )
        without = await client.post(
            "/api/equipment/test",
            json={"provider_id": "delonghi.ecam", "config": {"host": "coffee.local"}},
        )

    assert tested.status_code == 200 and tested.json()["ok"] is True
    assert harness.provider.tested_with[-1]["api_key"] == API_KEY
    assert_no_secret(tested.text)
    # Without the equipment there is no stored secret to fall back on.
    assert without.json()["detail"]["fields"] == {"api_key": "Required"}
    # A draft test stores nothing and publishes nothing.
    assert harness.hub.current(UUID(created["id"])) is None


class TargetedProvider:
    """A test hook that asks which stored equipment it tests."""

    manifest = ProviderManifest(
        id="treadmill", label="Treadmill", kind="treadmill", fields=(ConfigField("address", "Address"),)
    )

    def __init__(self) -> None:
        self.targets: list[UUID | None] = []

    async def test_connection(
        self, config: Mapping[str, Any], *, equipment_id: UUID | None = None
    ) -> ConnectionTestResult:
        self.targets.append(equipment_id)
        return ConnectionTestResult(ok=True, message="Connected")


@pytest.mark.asyncio
async def test_a_test_hook_that_asks_is_told_which_stored_equipment_it_tests(
    harness: Harness,
) -> None:
    targeted = TargetedProvider()
    harness.registry.register(targeted)
    async with harness.client() as client:
        stored = (
            await client.post(
                "/api/equipment",
                json={"provider_id": "treadmill", "name": "Walking pad", "config": {"address": "A"}},
            )
        ).json()
        coffee_machine = (await client.post("/api/equipment", json=coffee())).json()
        stored_test = await client.post(f"/api/equipment/{stored['id']}/test")
        draft_of_stored = await client.post(
            "/api/equipment/test",
            json={"provider_id": "treadmill", "equipment_id": stored["id"], "config": {"address": "B"}},
        )
        new_draft = await client.post(
            "/api/equipment/test", json={"provider_id": "treadmill", "config": {"address": "C"}}
        )
        # Equipment of another provider is not the equipment this draft tests.
        other_provider = await client.post(
            "/api/equipment/test",
            json={
                "provider_id": "treadmill",
                "equipment_id": coffee_machine["id"],
                "config": {"address": "D"},
            },
        )

    assert [answer.json()["ok"] for answer in (stored_test, draft_of_stored, new_draft, other_provider)] == [
        True,
        True,
        True,
        True,
    ]
    assert targeted.targets == [UUID(stored["id"]), UUID(stored["id"]), None, None]


class WrappedProvider:
    """A hook behind a ``**kwargs`` wrapper never declared ``equipment_id``."""

    manifest = ProviderManifest(id="wrapped", label="Wrapped", kind="device")

    def __init__(self) -> None:
        async def hook(config: Mapping[str, Any]) -> ConnectionTestResult:
            return ConnectionTestResult(ok=True, message="Connected")

        async def wrapper(*args: Any, **kwargs: Any) -> ConnectionTestResult:
            return await hook(*args, **kwargs)

        self.test_connection = wrapper


@pytest.mark.asyncio
async def test_a_hook_that_does_not_name_equipment_id_is_called_with_the_settings_alone(
    harness: Harness,
) -> None:
    harness.registry.register(WrappedProvider())
    async with harness.client() as client:
        stored = (
            await client.post("/api/equipment", json={"provider_id": "wrapped", "name": "W"})
        ).json()
        tested = await client.post(f"/api/equipment/{stored['id']}/test")

    assert (tested.json()["ok"], tested.json()["message"]) == (True, "Connected")


@pytest.mark.asyncio
async def test_without_secret_rights_a_secret_can_be_neither_set_nor_repointed() -> None:
    harness = Harness()
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        harness.may_change_secrets = False
        create = await client.post("/api/equipment", json=coffee())
        set_key = await client.put(
            f"/api/equipment/{created['id']}",
            json={"name": "Eletta", "config": {"host": "coffee.local", "api_key": NEW_KEY}},
        )
        repoint = await client.put(
            f"/api/equipment/{created['id']}",
            json={"name": "Eletta", "config": {"host": "evil.example"}},
        )
        repoint_test = await client.post(
            "/api/equipment/test",
            json={
                "provider_id": "delonghi.ecam",
                "equipment_id": created["id"],
                "config": {"host": "evil.example"},
            },
        )
        rename = await client.put(
            f"/api/equipment/{created['id']}",
            json={"name": "Renamed", "notes": "by a member", "config": {"host": "coffee.local"}},
        )
        own_key_test = await client.post(
            "/api/equipment/test",
            json={
                "provider_id": "delonghi.ecam",
                "equipment_id": created["id"],
                "config": {"host": "elsewhere.example", "api_key": NEW_KEY},
            },
        )

    for refused in (create, set_key, repoint, repoint_test):
        assert refused.status_code == 403
        assert refused.json()["detail"]["code"] == "equipment.secret_forbidden"
    assert harness.provider.tested_with[-1]["host"] == "elsewhere.example"
    assert all(call["host"] != "evil.example" for call in harness.provider.tested_with)
    assert rename.status_code == 200 and rename.json()["name"] == "Renamed"
    assert own_key_test.status_code == 200
    stored = harness.store.rows[UUID(created["id"])]
    assert stored.config["host"] == "coffee.local" and stored.secrets == {"api_key": API_KEY}


@pytest.mark.asyncio
async def test_a_setting_that_contains_the_secret_is_masked_and_kept_when_saved_back(
    harness: Harness,
) -> None:
    # A camera whose password is its user name, or part of its address.
    async with harness.client() as client:
        created = await client.post(
            "/api/equipment", json=coffee(host="admin-cam.local", api_key="admin")
        )
        loaded = (await client.get(f"/api/equipment/{created.json()['id']}")).json()
        # The edit form: every answered setting sent back, the secret as shown.
        saved = await client.put(
            f"/api/equipment/{loaded['id']}",
            json={"name": "Garage", "config": {**loaded["config"], "api_key": "••••••"}},
        )
        tested = await client.post(
            "/api/equipment/test",
            json={
                "provider_id": "delonghi.ecam",
                "equipment_id": loaded["id"],
                "config": loaded["config"],
            },
        )

    # No answer carries the secret, not even inside another setting.
    assert loaded["config"]["host"] == "••••••-cam.local"
    assert_no_secret(saved.text, "admin")
    assert saved.status_code == 200, saved.text
    assert tested.status_code == 200, tested.text
    assert harness.provider.tested_with[-1]["host"] == "admin-cam.local"
    stored = harness.store.rows[UUID(loaded["id"])]
    assert stored.config["host"] == "admin-cam.local"
    assert stored.secrets == {"api_key": "admin"}
    assert stored.name == "Garage"


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["unknown", "event", "events", "Eletta", "host"])
async def test_a_secret_that_spells_a_word_of_the_answer_leaves_the_answer_whole(
    harness: Harness, key: str
) -> None:
    # "unknown" is a new device's status and health; "event" and "events"
    # spell keys of the answer; "Eletta" is the name the user gave the device;
    # "host" is a setting's key.
    async with harness.client() as client:
        created = await client.post("/api/equipment", json=coffee(api_key=key))
        listed = await client.get("/api/equipment")
        equipment_id = created.json()["id"]
        harness.hub.record_event(
            UUID(equipment_id), kind="frame", summary=f"sent {key}", data={"key": key, key: 1}
        )
        diagnostics = await client.get(f"/api/equipment/{equipment_id}/diagnostics")
        tested = await client.post(f"/api/equipment/{equipment_id}/test")

    assert created.status_code == 201, created.text
    assert created.json()["state"]["health"] == "unknown"
    assert sorted(created.json()["config"]) == ["auto_off", "cup", "host", "port"]
    assert listed.status_code == 200 and [item["id"] for item in listed.json()] == [equipment_id]
    assert diagnostics.status_code == 200, diagnostics.text
    body = diagnostics.json()
    assert body["name"] == "Eletta"
    (event,) = body["events"]
    assert (event["level"], event["direction"]) == ("info", "internal")
    # Inside what the provider wrote a key is masked too.
    assert event["summary"] == "sent ••••••" and event["data"] == {"key": "••••••", "••••••": 1}
    assert tested.status_code == 200 and tested.json()["state"]["health"] == "ok"
    assert tested.json()["state"]["metrics"] == {"cups": 12}


@pytest.mark.asyncio
async def test_the_diagnostics_resume_after_an_event_whose_id_contains_the_secret(
    harness: Harness,
) -> None:
    # A two-digit PIN is the sequence number of the device's 12th event.
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee(api_key="12"))).json()
        equipment_id = UUID(created["id"])
        events = [
            harness.hub.record_event(equipment_id, kind="tick", summary=str(n)) for n in range(12)
        ]
        newest = (
            await client.get(f"/api/equipment/{equipment_id}/diagnostics", params={"limit": 1})
        ).json()
        resumed = await client.get(
            f"/api/equipment/{equipment_id}/diagnostics",
            params={"after": newest["latest_event_id"]},
        )

    assert newest["latest_event_id"] == events[-1].id
    assert [event["id"] for event in newest["events"]] == [events[-1].id]
    assert resumed.json()["events"] == []


@pytest.mark.asyncio
async def test_the_mask_sent_back_is_not_a_secret_change() -> None:
    harness = Harness()
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        harness.may_change_secrets = False
        renamed = await client.put(
            f"/api/equipment/{created['id']}",
            json={"name": "Renamed", "config": {**created["config"], "api_key": "••••••"}},
        )

    assert renamed.status_code == 200, renamed.text
    assert harness.store.rows[UUID(created["id"])].secrets == {"api_key": API_KEY}


@pytest.mark.asyncio
async def test_deleted_equipment_is_gone_with_its_state(harness: Harness) -> None:
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        equipment_id = UUID(created["id"])
        harness.hub.publish(equipment_id, EquipmentState(status="ready", health=Health.OK))
        deleted = await client.delete(f"/api/equipment/{equipment_id}")
        again = await client.get(f"/api/equipment/{equipment_id}")

    assert deleted.status_code == 204
    assert again.status_code == 404
    assert harness.hub.current(equipment_id) is None
    assert [change.kind for change in harness.changes] == ["created", "deleted"]
    assert harness.changes[-1].record is None


@pytest.mark.asyncio
async def test_equipment_of_an_uninstalled_provider_is_listed_but_not_changed(
    harness: Harness,
) -> None:
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        harness.registry._providers.pop("delonghi.ecam")
        listed = await client.get("/api/equipment")
        updated = await client.put(
            f"/api/equipment/{created['id']}", json={"name": "X", "config": {}}
        )

    (item,) = listed.json()
    assert item["provider_available"] is False
    assert item["state"]["status"] == "unavailable" and item["state"]["health"] == "error"
    assert item["stored_secrets"] == ["api_key"]
    assert_no_secret(listed.text)
    assert updated.status_code == 409
    assert updated.json()["detail"]["code"] == "equipment.provider_unavailable"


Frames = list[tuple[str, dict[str, Any]]]


async def _stream_frames(
    app: FastAPI,
    path: str,
    count: int,
    *,
    until: Callable[[Frames], bool] | None = None,
    ended: list[bool] | None = None,
    opened: asyncio.Event | None = None,
) -> tuple[dict[str, str], Frames]:
    """The first ``count`` events of an event stream at ``path``, or those
    up to the one ``until`` accepts, or all of them if the stream ends
    (then ``ended`` gets True when it ended cleanly).

    ``opened`` is set with the first frame. A change the opening frame must
    not hold waits for it, not for a timer: the first frame is built before
    the response starts, and on a slow runner a timer can fire before that.

    httpx's ASGI transport reads a whole body before it answers, so the
    stream is read from the ASGI messages and the request then cancelled.
    """

    frames: list[tuple[str, dict[str, Any]]] = []
    headers: dict[str, str] = {}
    buffer = ""
    enough = asyncio.Event()

    async def receive() -> dict[str, Any]:
        await enough.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal buffer
        if message["type"] == "http.response.start":
            headers.update({key.decode(): value.decode() for key, value in message["headers"]})
            headers[":status"] = str(message["status"])
            return
        buffer += message.get("body", b"").decode()
        while "\n\n" in buffer:
            block, buffer = buffer.split("\n\n", 1)
            event, data = "", None
            for line in block.splitlines():
                if line.startswith("event: "):
                    event = line.removeprefix("event: ")
                elif line.startswith("data: "):
                    data = json.loads(line.removeprefix("data: "))
            if data is not None and len(frames) < count and not enough.is_set():
                frames.append((event, data))
                if opened is not None:
                    opened.set()
                if until is not None and until(frames):
                    enough.set()
        if len(frames) >= count:
            enough.set()

    route, _, query = path.partition("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": route,
        "raw_path": route.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(b"accept", b"text/event-stream")],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
    }
    task = asyncio.create_task(app(scope, receive, send))
    waiter = asyncio.create_task(enough.wait())
    try:
        done, _ = await asyncio.wait({task, waiter}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        assert done, "the stream sent what was expected within 5 s"
        if task in done and ended is not None:
            ended.append(task.exception() is None)
    finally:
        waiter.cancel()
        task.cancel()
        await asyncio.gather(task, waiter, return_exceptions=True)
    return headers, frames


async def _joined(task: asyncio.Task[None], opened: asyncio.Event) -> None:
    """Await a change that waits for ``opened``; if the stream never opened,
    the change is cancelled, so the test fails on its frames, not by hanging."""

    if not opened.is_set():
        task.cancel()
    await asyncio.gather(task, return_exceptions=not opened.is_set())


@pytest.mark.asyncio
async def test_the_diagnostics_stream_sends_new_events_as_the_runtime_records_them(
    harness: Harness,
) -> None:
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        equipment_id = UUID(created["id"])
        first = harness.hub.record_event(equipment_id, kind="state", summary="Standby")
        harness.hub.publish(equipment_id, EquipmentState(status="standby", health=Health.WARNING))

        opened = asyncio.Event()

        async def runtime() -> None:
            await opened.wait()
            harness.hub.record_event(
                equipment_id,
                kind="frame",
                summary=f"key {API_KEY} accepted",
                direction="in",
                raw_hex="d00775",
            )
            harness.hub.publish(
                equipment_id, EquipmentState(status="brewing", health=Health.OK, metrics={"progress": 40})
            )

        task = asyncio.create_task(runtime())
        headers, frames = await _stream_frames(
            harness.app, f"/api/equipment/{equipment_id}/diagnostics/events", 4, opened=opened
        )
        await _joined(task, opened)

    assert headers[":status"] == "200"
    assert headers["content-type"].startswith("text/event-stream")

    assert all(event == "diagnostics" for event, _ in frames)
    opening = frames[0][1]
    assert opening["state"]["status"] == "standby"
    assert opening["freshness"]["state"] == "live"
    assert [event["id"] for event in opening["events"]] == [first.id]
    later = [frame for _, frame in frames[1:] if frame["events"]]
    assert later, "the recorded event reached the stream"
    assert later[0]["events"][0]["summary"] == "key •••••• accepted"
    assert later[0]["events"][0]["direction"] == "in"
    assert all(first.id not in [event["id"] for event in frame["events"]] for _, frame in frames[1:])
    assert frames[-1][1]["state"]["status"] == "brewing"
    assert_no_secret([frame for _, frame in frames])


@pytest.mark.asyncio
async def test_the_diagnostics_resume_after_the_last_event_a_client_has(harness: Harness) -> None:
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        equipment_id = UUID(created["id"])
        events = [
            harness.hub.record_event(equipment_id, kind="tick", summary=str(n)) for n in range(5)
        ]
        newest = await client.get(
            f"/api/equipment/{equipment_id}/diagnostics", params={"limit": 2}
        )
        resumed = await client.get(
            f"/api/equipment/{equipment_id}/diagnostics", params={"after": events[2].id}
        )
        foreign = await client.get(
            f"/api/equipment/{equipment_id}/diagnostics", params={"after": "0000-99"}
        )

    assert [event["summary"] for event in newest.json()["events"]] == ["4", "3"]
    assert newest.json()["latest_event_id"] == events[4].id
    assert [event["summary"] for event in resumed.json()["events"]] == ["4", "3"]
    # An id from before a restart does not hide the feed.
    assert len(foreign.json()["events"]) == 5


@pytest.mark.asyncio
async def test_the_status_stream_follows_every_device_of_the_caller(harness: Harness) -> None:
    async with harness.client() as client:
        first = (await client.post("/api/equipment", json=coffee())).json()
        second = (await client.post("/api/equipment", json={**coffee(), "name": "Second"})).json()
        stranger = uuid7()
        opened = asyncio.Event()

        async def runtime() -> None:
            await opened.wait()
            harness.hub.publish(stranger, EquipmentState(status="elsewhere"))
            harness.hub.publish(UUID(second["id"]), EquipmentState(status="ready", health=Health.OK))

        task = asyncio.create_task(runtime())
        _, frames = await _stream_frames(
            harness.app, "/api/equipment/status/events", 2, opened=opened
        )
        await _joined(task, opened)

    assert [event for event, _ in frames] == ["status", "status"]
    opening = {item["id"]: item["state"]["status"] for item in frames[0][1]["items"]}
    assert opening == {first["id"]: "unknown", second["id"]: "unknown"}
    later = {item["id"]: item["state"]["status"] for item in frames[1][1]["items"]}
    assert later == {first["id"]: "unknown", second["id"]: "ready"}
    assert str(stranger) not in json.dumps(frames)


def _quotes(frames: Frames, text: str) -> bool:
    return text in json.dumps(frames, ensure_ascii=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", ["diagnostics", "status"])
async def test_a_secret_changed_while_a_stream_is_open_is_masked_in_it(
    harness: Harness, stream: str
) -> None:
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        equipment_id = UUID(created["id"])
        path = (
            f"/api/equipment/{equipment_id}/diagnostics/events"
            if stream == "diagnostics"
            else "/api/equipment/status/events"
        )

        async def owner_rotates_the_key() -> None:
            await asyncio.sleep(0.1)
            changed = await client.put(
                f"/api/equipment/{equipment_id}", json={"name": "Eletta", "config": coffee(api_key=NEW_KEY)["config"]}
            )
            assert changed.status_code == 200
            # The runtime got the new key through on_change and quotes it,
            # and the old one too.
            assert harness.changes[-1].record.secrets == {"api_key": NEW_KEY}
            harness.hub.record_event(equipment_id, kind="auth", summary=f"key {NEW_KEY} accepted")
            harness.hub.record_event(equipment_id, kind="auth", summary=f"key {API_KEY} retired")
            harness.hub.publish(
                equipment_id,
                EquipmentState(status="online", health=Health.OK, detail=f"auth {NEW_KEY}"),
            )

        task = asyncio.create_task(owner_rotates_the_key())
        _, frames = await _stream_frames(
            harness.app, path, 50, until=lambda frames: _quotes(frames, "auth ")
        )
        await task

    assert _quotes(frames, "auth ••••••"), "the frame after the change reached the client"
    if stream == "diagnostics":
        summaries = [event["summary"] for _, frame in frames for event in frame["events"]]
        assert "key •••••• accepted" in summaries and "key •••••• retired" in summaries
    assert_no_secret([frame for _, frame in frames])


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["cleans", "cannot clean"])
async def test_what_the_runtime_kept_quoting_a_replaced_key_reaches_no_later_reader(
    harness: Harness, source: str
) -> None:
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        equipment_id = UUID(created["id"])
        harness.hub.record_event(
            equipment_id,
            kind=f"auth {API_KEY}",
            summary=f"key {API_KEY} accepted",
            data={"key": API_KEY},
            raw_hex=f"00{API_KEY}",
        )
        harness.hub.publish(
            equipment_id,
            EquipmentState(
                status=f"online {API_KEY}",
                health=Health.OK,
                detail=f"auth {API_KEY}",
                metrics={"session": API_KEY},
                facts={"Key": API_KEY},
            ),
        )
        if source == "cannot clean":

            async def broken(*_: object) -> None:
                raise RuntimeError("source down")

            harness.hub.retire_secrets = broken  # type: ignore[method-assign]

        rotated = await client.put(
            f"/api/equipment/{equipment_id}",
            json={"name": "Eletta", "config": coffee(api_key=NEW_KEY)["config"]},
        )
        assert rotated.status_code == 200
        diagnostics = (await client.get(f"/api/equipment/{equipment_id}/diagnostics")).json()
        listed = (await client.get("/api/equipment")).json()
        _, frames = await _stream_frames(
            harness.app, f"/api/equipment/{equipment_id}/diagnostics/events", 1
        )

    assert_no_secret([diagnostics, listed, frames])
    if source == "cleans":
        (event,) = diagnostics["events"]
        assert (event["kind"], event["summary"], event["data"], event["raw_hex"]) == (
            "auth ••••••", "key •••••• accepted", {"key": "••••••"}, "00••••••"
        )
        state = diagnostics["state"]
        assert (state["status"], state["detail"], state["metrics"], state["facts"]) == (
            "online ••••••", "auth ••••••", {"session": "••••••"}, {"Key": "••••••"}
        )
    else:
        assert diagnostics["events"] == [] and diagnostics["state"]["status"] == "unknown"


@pytest.mark.asyncio
async def test_a_replaced_key_the_runtime_quotes_late_is_masked(harness: Harness) -> None:
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        equipment_id = UUID(created["id"])
        rotated = await client.put(
            f"/api/equipment/{equipment_id}",
            json={"name": "Eletta", "config": coffee(api_key=NEW_KEY)["config"]},
        )
        assert rotated.status_code == 200
        # A call that started on the old key ends after the switch.
        harness.hub.record_event(
            equipment_id, kind="auth", summary=f"late {API_KEY} rejected", data={"key": API_KEY}
        )
        harness.hub.publish(
            equipment_id,
            EquipmentState(status="offline", health=Health.ERROR, detail=f"{API_KEY} refused"),
        )
        diagnostics = (await client.get(f"/api/equipment/{equipment_id}/diagnostics")).json()

    assert [event["summary"] for event in diagnostics["events"]] == ["late •••••• rejected"]
    assert diagnostics["events"][0]["data"] == {"key": "••••••"}
    assert diagnostics["state"]["detail"] == "•••••• refused"
    assert_no_secret(diagnostics)


@pytest.mark.asyncio
async def test_a_new_key_that_contains_the_old_one_is_masked_whole(harness: Harness) -> None:
    longer = f"{API_KEY}-2027"
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        equipment_id = UUID(created["id"])
        rotated = await client.put(
            f"/api/equipment/{equipment_id}",
            json={"name": "Eletta", "config": coffee(api_key=longer)["config"]},
        )
        assert rotated.status_code == 200
        harness.hub.record_event(equipment_id, kind="auth", summary=f"key {longer} ok")
        harness.hub.publish(
            equipment_id, EquipmentState(status="online", health=Health.OK, detail=f"using {longer}")
        )
        diagnostics = (await client.get(f"/api/equipment/{equipment_id}/diagnostics")).json()
        one = (await client.get(f"/api/equipment/{equipment_id}")).json()

    assert [event["summary"] for event in diagnostics["events"]] == ["key •••••• ok"]
    assert diagnostics["state"]["detail"] == one["state"]["detail"] == "using ••••••"


@pytest.mark.asyncio
async def test_no_answer_during_a_rotation_carries_the_old_key(harness: Harness) -> None:
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        equipment_id = UUID(created["id"])
        harness.hub.publish(
            equipment_id, EquipmentState(status="online", health=Health.OK, detail=f"auth {API_KEY}")
        )
        # A database-backed source takes a while to remember a retired key.
        remembering, release = asyncio.Event(), asyncio.Event()
        remember = harness.hub.retire_secrets

        async def slow_retire(*args: Any) -> None:
            remembering.set()
            await release.wait()
            await remember(*args)

        harness.hub.retire_secrets = slow_retire  # type: ignore[method-assign]
        put = asyncio.create_task(
            client.put(
                f"/api/equipment/{equipment_id}",
                json={"name": "Eletta", "config": coffee(api_key=NEW_KEY)["config"]},
            )
        )
        await asyncio.wait_for(remembering.wait(), timeout=5)
        meanwhile = (await client.get(f"/api/equipment/{equipment_id}")).json()
        release.set()
        rotated = await put

    assert rotated.status_code == 200
    assert rotated.json()["state"]["detail"] == meanwhile["state"]["detail"] == "auth ••••••"
    assert_no_secret([rotated.json(), meanwhile])


@pytest.mark.asyncio
async def test_overlapping_rotations_keep_the_newest_key_masked_whole(harness: Harness) -> None:
    first, second = f"{API_KEY}-2027", f"{API_KEY}-2027-b"
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        equipment_id = UUID(created["id"])
        switching, release = asyncio.Event(), asyncio.Event()

        async def slow_first_switch(change: EquipmentChange) -> None:
            if not switching.is_set():
                switching.set()
                await release.wait()

        harness.runtime = slow_first_switch

        def rotate(key: str) -> Awaitable[httpx.Response]:
            return client.put(
                f"/api/equipment/{equipment_id}",
                json={"name": "Eletta", "config": coffee(api_key=key)["config"]},
            )

        earlier = asyncio.create_task(rotate(first))
        await asyncio.wait_for(switching.wait(), timeout=5)
        assert (await rotate(second)).status_code == 200
        release.set()
        assert (await earlier).status_code == 200
        harness.hub.record_event(equipment_id, kind="auth", summary=f"late {API_KEY} rejected")
        harness.hub.record_event(equipment_id, kind="auth", summary=f"key {second} ok")
        harness.hub.publish(
            equipment_id, EquipmentState(status="online", health=Health.OK, detail=f"using {second}")
        )
        diagnostics = (await client.get(f"/api/equipment/{equipment_id}/diagnostics")).json()
        one = (await client.get(f"/api/equipment/{equipment_id}")).json()

    assert [event["summary"] for event in diagnostics["events"]] == [
        "key •••••• ok",
        "late •••••• rejected",
    ]
    assert diagnostics["state"]["detail"] == one["state"]["detail"] == "using ••••••"


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["switches", "is abandoned"])
async def test_a_replaced_key_is_masked_while_the_runtime_switches_and_after(
    harness: Harness, runtime: str
) -> None:
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        equipment_id = UUID(created["id"])
        harness.hub.record_event(equipment_id, kind="auth", summary=f"key {API_KEY} accepted")
        switching, release = asyncio.Event(), asyncio.Event()

        async def reconnect(change: EquipmentChange) -> None:
            switching.set()
            try:
                await release.wait()
            finally:
                # Quoted with the old key while the runtime switched, or as
                # it was torn down.
                harness.hub.record_event(equipment_id, kind="auth", summary=f"closing {API_KEY}")

        harness.runtime = reconnect
        put = asyncio.create_task(
            client.put(
                f"/api/equipment/{equipment_id}",
                json={"name": "Eletta", "config": coffee(api_key=NEW_KEY)["config"]},
            )
        )
        await asyncio.wait_for(switching.wait(), timeout=5)
        during = (await client.get(f"/api/equipment/{equipment_id}/diagnostics")).json()
        if runtime == "switches":
            release.set()
            assert (await put).status_code == 200
        else:
            put.cancel()
            await asyncio.gather(put, return_exceptions=True)
        after = (await client.get(f"/api/equipment/{equipment_id}/diagnostics")).json()

    assert [event["summary"] for event in during["events"]] == ["key •••••• accepted"]
    assert [event["summary"] for event in after["events"]] == ["closing ••••••", "key •••••• accepted"]
    assert_no_secret([during, after])


@pytest.mark.asyncio
async def test_the_diagnostics_stream_ends_when_its_equipment_is_deleted(harness: Harness) -> None:
    async with harness.client() as client:
        created = (await client.post("/api/equipment", json=coffee())).json()
        equipment_id = UUID(created["id"])

        opened = asyncio.Event()

        async def delete() -> None:
            await opened.wait()
            assert (await client.delete(f"/api/equipment/{equipment_id}")).status_code == 204

        task = asyncio.create_task(delete())
        ended: list[bool] = []
        _, frames = await _stream_frames(
            harness.app,
            f"/api/equipment/{equipment_id}/diagnostics/events",
            1000,
            ended=ended,
            opened=opened,
        )
        await _joined(task, opened)

    assert frames and all(event == "diagnostics" for event, _ in frames)
    assert ended == [True]


@pytest.mark.asyncio
async def test_the_status_stream_shows_equipment_added_while_it_is_open(harness: Harness) -> None:
    async with harness.client() as client:
        first = (await client.post("/api/equipment", json=coffee())).json()
        added: dict[str, Any] = {}
        opened = asyncio.Event()

        async def add() -> None:
            await opened.wait()
            added.update((await client.post("/api/equipment", json={**coffee(), "name": "Second"})).json())
            harness.hub.publish(UUID(added["id"]), EquipmentState(status="ready", health=Health.OK))

        task = asyncio.create_task(add())
        _, frames = await _stream_frames(
            harness.app,
            "/api/equipment/status/events",
            50,
            until=lambda frames: len(frames[-1][1]["items"]) == 2
            and frames[-1][1]["items"][1]["state"]["status"] == "ready",
            opened=opened,
        )
        await _joined(task, opened)

    assert [item["id"] for item in frames[0][1]["items"]] == [first["id"]]
    assert [item["id"] for item in frames[-1][1]["items"]] == [first["id"], added["id"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["create", "update"])
async def test_a_change_whose_answer_cannot_be_built_is_not_stored(command: str) -> None:
    harness = Harness()
    async with harness.client() as client:
        existing = (await client.post("/api/equipment", json=coffee())).json()
        before = dict(harness.store.rows)
        changes = len(harness.changes)

        async def broken(_: UUID) -> EquipmentState | None:
            raise RuntimeError("state source down")

        harness.hub.state = broken  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="state source down"):
            if command == "create":
                await client.post("/api/equipment", json={**coffee(), "name": "Second"})
            else:
                await client.put(
                    f"/api/equipment/{existing['id']}",
                    json={"name": "Renamed", "config": coffee(api_key=NEW_KEY)["config"]},
                )

    assert harness.store.rows == before
    assert len(harness.changes) == changes, "the runtime heard of no change"


def test_a_manifest_refuses_a_form_a_client_could_not_render() -> None:
    with pytest.raises(ValueError, match="string or text"):
        ConfigField("pin", "PIN", type=FieldType.INTEGER, secret=True)
    with pytest.raises(ValueError, match="needs options"):
        ConfigField("mode", "Mode", type=FieldType.SELECT)
    with pytest.raises(ValueError, match="Default"):
        ConfigField("port", "Port", type=FieldType.INTEGER, default="x")
    with pytest.raises(ValueError, match="cannot have a default"):
        ConfigField("key", "Key", secret=True, default="x")
    with pytest.raises(ValueError, match="repeats"):
        ProviderManifest(
            id="dup", label="Dup", fields=(ConfigField("a", "A"), ConfigField("a", "B"))
        )
    with pytest.raises(ValueError, match="identifier"):
        ProviderManifest(id="Bad Id", label="Bad")


def test_the_registry_loads_providers_from_the_application_entry_point_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inator_backend_kit.equipment import providers as module

    class Loaded:
        def __init__(self, name: str, value: Any) -> None:
            self.name = name
            self._value = value

        def load(self) -> Any:
            return self._value

    seen: list[str] = []

    def fake_entry_points(*, group: str) -> list[Loaded]:
        seen.append(group)
        return [
            Loaded("a-instance", CoffeeProvider()),
            Loaded("b-class", ManualProvider),
            Loaded(
                "c-factory",
                lambda: type(
                    "Factory", (), {"manifest": ProviderManifest(id="made", label="Made")}
                )(),
            ),
        ]

    monkeypatch.setattr(module, "entry_points", fake_entry_points)
    registry = ProviderRegistry.from_entry_points("cookinator.equipment")

    assert seen == ["cookinator.equipment"]
    assert [provider.manifest.id for provider in registry.all()] == [
        "delonghi.ecam",
        "manual",
        "made",
    ]
    with pytest.raises(ValueError, match="already registered"):
        registry.register(ManualProvider())

    def not_a_provider(*, group: str) -> list[Loaded]:
        return [Loaded("broken", lambda: object())]

    monkeypatch.setattr(module, "entry_points", not_a_provider)
    with pytest.raises(TypeError, match="'broken'"):
        ProviderRegistry.from_entry_points("cookinator.equipment")
