"""The equipment routes: ``create_equipment_router(EquipmentRouterConfig)``.

::

    GET    /equipment/providers                     manifests (the settings forms)
    GET    /equipment                               list
    POST   /equipment                               create (201)
    POST   /equipment/test                          test settings before saving
    GET    /equipment/status/events                 SSE ``status``: every device's state
    GET    /equipment/{id}                          one
    PUT    /equipment/{id}                          update (secrets left blank are kept)
    DELETE /equipment/{id}                          delete (204)
    POST   /equipment/{id}/test                     test stored equipment
    GET    /equipment/{id}/diagnostics              state, freshness, newest events
    GET    /equipment/{id}/diagnostics/events       SSE ``diagnostics`` frames

docs/equipment.md is the contract.
"""


from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from pydantic import Field

from ..api_models import StrictResponseModel
from ..http_error_responses import application_error_responses
from ..sse import ServerSentEvent, event_stream
from ..validation import StrictRequestModel, bounded_collection, bounded_json, bounded_string
from .config import CONFIG_MAX_BYTES, scrub_secrets
from .errors import (
    EQUIPMENT_CONFIG_INVALID,
    EQUIPMENT_ERROR_CATALOG,
    EQUIPMENT_NOT_FOUND,
    EQUIPMENT_PROVIDER_UNAVAILABLE,
    EQUIPMENT_PROVIDER_UNKNOWN,
    EQUIPMENT_SECRET_FORBIDDEN,
    EQUIPMENT_TEST_UNSUPPORTED,
)
from .providers import ProviderRegistry
from .service import (
    DEFAULT_TEST_TIMEOUT_SECONDS,
    EquipmentRecord,
    EquipmentRepository,
    EquipmentService,
    OnEquipmentChange,
)
from .state import EquipmentStateHub, EquipmentStateSource

DEFAULT_DIAGNOSTICS_LIMIT = 100
MAX_DIAGNOSTICS_LIMIT = 200

ProviderId = Annotated[
    str, bounded_string(min_length=1, max_length=64, strip_whitespace=True, single_line=True)
]
EquipmentName = Annotated[
    str, bounded_string(min_length=1, max_length=160, strip_whitespace=True, single_line=True)
]
EquipmentNotes = Annotated[str, bounded_string(max_length=4000, strip_whitespace=True)]
SettingKey = Annotated[str, bounded_string(min_length=1, max_length=64, single_line=True)]
ConfigValues = Annotated[
    dict[SettingKey, Any],
    bounded_collection(max_length=200),
    bounded_json(max_bytes=CONFIG_MAX_BYTES),
]
SecretKeys = Annotated[list[SettingKey], bounded_collection(max_length=50)]


class EquipmentCreateIn(StrictRequestModel):
    provider_id: ProviderId
    name: EquipmentName
    notes: EquipmentNotes | None = None
    config: ConfigValues = Field(default_factory=dict)


class EquipmentUpdateIn(StrictRequestModel):
    """The provider cannot change. A secret setting left out or blank keeps
    the stored value; ``clear_secrets`` removes stored ones."""

    name: EquipmentName
    notes: EquipmentNotes | None = None
    config: ConfigValues = Field(default_factory=dict)
    clear_secrets: SecretKeys = Field(default_factory=list)


class ConnectionTestIn(StrictRequestModel):
    """Settings to test before saving; with ``equipment_id`` a blank secret
    is the stored one."""

    provider_id: ProviderId
    config: ConfigValues = Field(default_factory=dict)
    equipment_id: UUID | None = None
    clear_secrets: SecretKeys = Field(default_factory=list)


class FieldOptionOut(StrictResponseModel):
    value: str
    label: str


class ConfigFieldOut(StrictResponseModel):
    key: str
    label: str
    type: Literal["string", "text", "integer", "number", "boolean", "select"]
    help: str | None
    required: bool
    secret: bool
    default: str | int | float | bool | None
    options: list[FieldOptionOut]
    placeholder: str | None
    minimum: float | None
    maximum: float | None
    max_length: int | None


class ProviderManifestOut(StrictResponseModel):
    id: str
    label: str
    description: str
    kind: str
    fields: list[ConfigFieldOut]
    capabilities: list[str]
    can_test: bool
    extra_config: bool
    stale_after_seconds: float
    extensions: dict[str, Any]


class EquipmentStateOut(StrictResponseModel):
    status: str
    health: Literal["ok", "warning", "error", "unknown"]
    detail: str | None
    metrics: dict[str, str | int | float | bool | None]
    facts: dict[str, str]
    updated_at: datetime | None
    stale: bool = False


class EquipmentOut(StrictResponseModel):
    id: UUID
    provider_id: str
    provider_label: str | None
    provider_available: bool
    kind: str | None
    name: str
    notes: str | None
    config: dict[str, Any]
    stored_secrets: list[str]
    capabilities: list[str]
    can_test: bool
    state: EquipmentStateOut
    created_at: datetime | None
    updated_at: datetime | None


class ConnectionTestOut(StrictResponseModel):
    ok: bool
    message: str
    details: dict[str, str | int | float | bool | None]
    state: EquipmentStateOut | None
    checked_at: datetime


class FreshnessOut(StrictResponseModel):
    state: Literal["live", "stale", "never"]
    last_update_at: datetime | None
    age_seconds: float | None
    stale_after_seconds: float


class DiagnosticEventOut(StrictResponseModel):
    id: str
    at: datetime
    kind: str
    summary: str
    level: Literal["info", "warning", "error"]
    direction: Literal["in", "out", "internal"]
    data: dict[str, Any] | None
    raw_hex: str | None


class EquipmentDiagnosticsOut(StrictResponseModel):
    equipment_id: UUID
    name: str
    provider_id: str
    provider_label: str | None
    state: EquipmentStateOut
    freshness: FreshnessOut
    events: list[DiagnosticEventOut]
    latest_event_id: str | None


def _allow_secret_changes() -> bool:
    return True


@dataclass
class EquipmentRouterConfig:
    """Glue for the equipment routes.

    registry:          the installed providers (``ProviderRegistry.from_entry_points``).
    get_repository:    FastAPI dependency answering the caller's
                       :class:`EquipmentRepository`.
    stream_recheck:    FastAPI dependency answering the ``AccessRecheck`` an open
                       stream runs every ``stream_recheck_seconds``, or None for
                       none (see ``event_stream``); required on purpose.
    state:             where live state and events come from; an
                       :class:`EquipmentStateHub` the runtime publishes to by default.
    read_dependencies: dependencies of every route (authentication, workspace).
    write_dependencies:
                       dependencies of create, update, delete and both tests.
    may_change_secrets:
                       FastAPI dependency answering whether the caller may set,
                       remove or re-point stored secrets; everyone may by default.
    on_change:         awaited after a create, update or delete is stored, with
                       the record (secrets included) for the device runtime. A
                       failure is logged and does not fail the request.
    """

    registry: ProviderRegistry
    get_repository: Callable[..., Any]
    stream_recheck: Callable[..., Any]
    state: EquipmentStateSource = field(default_factory=EquipmentStateHub)
    read_dependencies: Sequence[Callable[..., Any]] = ()
    write_dependencies: Sequence[Callable[..., Any]] = ()
    may_change_secrets: Callable[..., Any] = _allow_secret_changes
    on_change: OnEquipmentChange | None = None
    test_timeout_seconds: float = DEFAULT_TEST_TIMEOUT_SECONDS
    diagnostics_limit: int = DEFAULT_DIAGNOSTICS_LIMIT
    stream_refresh_seconds: float = 10.0
    stream_recheck_seconds: float = 60.0
    stream_max_age_seconds: float | None = None


_SSE_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "A server-sent event stream",
        "content": {"text/event-stream": {"schema": {"type": "string"}}},
    }
}


def _responses(*codes: str) -> dict[int | str, dict[str, Any]]:
    return application_error_responses(EQUIPMENT_ERROR_CATALOG, *codes)


def create_equipment_router(
    cfg: EquipmentRouterConfig,
    *,
    prefix: str = "/equipment",
    tags: Sequence[str] = ("equipment",),
) -> APIRouter:
    if not isinstance(cfg.registry, ProviderRegistry):
        raise TypeError("EquipmentRouterConfig.registry must be a ProviderRegistry")
    for name in ("test_timeout_seconds", "stream_refresh_seconds", "stream_recheck_seconds"):
        value = getattr(cfg, name)
        if isinstance(value, bool) or not value > 0:
            raise ValueError(f"EquipmentRouterConfig.{name} must be positive")
    if not 1 <= cfg.diagnostics_limit <= MAX_DIAGNOSTICS_LIMIT:
        raise ValueError(
            f"EquipmentRouterConfig.diagnostics_limit must be 1..{MAX_DIAGNOSTICS_LIMIT}"
        )

    router = APIRouter(
        prefix=prefix,
        tags=list(tags),
        dependencies=[Depends(dependency) for dependency in cfg.read_dependencies],
    )
    writes = [Depends(dependency) for dependency in cfg.write_dependencies]

    def service(
        repository: EquipmentRepository = Depends(cfg.get_repository),
    ) -> EquipmentService:
        return EquipmentService(
            registry=cfg.registry,
            repository=repository,
            state=cfg.state,
            on_change=cfg.on_change,
            test_timeout_seconds=cfg.test_timeout_seconds,
        )

    Service = Annotated[EquipmentService, Depends(service)]
    MayChangeSecrets = Annotated[bool, Depends(cfg.may_change_secrets)]
    Recheck = Annotated[Any, Depends(cfg.stream_recheck)]
    Limit = Annotated[int, Query(ge=1, le=MAX_DIAGNOSTICS_LIMIT)]
    After = Annotated[str | None, Query(max_length=64)]

    def stream(frames: AsyncIterator[ServerSentEvent], recheck: Any) -> StreamingResponse:
        return event_stream(
            frames,
            recheck=recheck,
            recheck_seconds=cfg.stream_recheck_seconds,
            max_age_seconds=cfg.stream_max_age_seconds,
        )

    @router.get("/providers", response_model=list[ProviderManifestOut])
    async def list_equipment_providers(equipment: Service) -> list[dict[str, Any]]:
        return equipment.manifests()

    @router.get("/status/events", response_class=StreamingResponse, responses=_SSE_RESPONSES)
    async def equipment_status_events(equipment: Service, recheck: Recheck) -> StreamingResponse:
        # The caller's equipment as the stream opens: a stream never reads
        # another scope's devices, and reopens (max age, reconnect) to see
        # equipment added since.
        records = await equipment.repository.list_equipment()

        async def frames() -> AsyncIterator[ServerSentEvent]:
            last: list[dict[str, Any]] | None = None
            while True:
                items = []
                for record in records:
                    state = await equipment.state_json(record)
                    items.append({"id": str(record.id), "state": _scrubbed(state, record)})
                encoded = _encoded(items)
                if encoded != last:
                    last = encoded
                    yield ServerSentEvent({"items": encoded}, event="status")
                await equipment.state.wait_for_change(
                    None, timeout=cfg.stream_refresh_seconds
                )

        return stream(frames(), recheck)

    @router.post(
        "/test",
        response_model=ConnectionTestOut,
        dependencies=writes,
        responses=_responses(
            EQUIPMENT_PROVIDER_UNKNOWN,
            EQUIPMENT_CONFIG_INVALID,
            EQUIPMENT_TEST_UNSUPPORTED,
            EQUIPMENT_NOT_FOUND,
            EQUIPMENT_SECRET_FORBIDDEN,
        ),
    )
    async def test_equipment_settings(
        payload: ConnectionTestIn, equipment: Service, may_change_secrets: MayChangeSecrets
    ) -> dict[str, Any]:
        return await equipment.test_draft(
            provider_id=payload.provider_id,
            config=payload.config,
            equipment_id=payload.equipment_id,
            clear_secrets=payload.clear_secrets,
            may_change_secrets=may_change_secrets,
        )

    @router.get("", response_model=list[EquipmentOut])
    async def list_equipment(equipment: Service) -> list[dict[str, Any]]:
        return await equipment.list()

    @router.post(
        "",
        response_model=EquipmentOut,
        status_code=201,
        dependencies=writes,
        responses=_responses(
            EQUIPMENT_PROVIDER_UNKNOWN, EQUIPMENT_CONFIG_INVALID, EQUIPMENT_SECRET_FORBIDDEN
        ),
    )
    async def create_equipment(
        payload: EquipmentCreateIn, equipment: Service, may_change_secrets: MayChangeSecrets
    ) -> dict[str, Any]:
        return await equipment.create(
            provider_id=payload.provider_id,
            name=payload.name,
            notes=payload.notes or None,
            config=payload.config,
            may_change_secrets=may_change_secrets,
        )

    @router.get(
        "/{equipment_id}", response_model=EquipmentOut, responses=_responses(EQUIPMENT_NOT_FOUND)
    )
    async def get_equipment(equipment_id: UUID, equipment: Service) -> dict[str, Any]:
        return await equipment.get(equipment_id)

    @router.put(
        "/{equipment_id}",
        response_model=EquipmentOut,
        dependencies=writes,
        responses=_responses(
            EQUIPMENT_NOT_FOUND,
            EQUIPMENT_PROVIDER_UNAVAILABLE,
            EQUIPMENT_CONFIG_INVALID,
            EQUIPMENT_SECRET_FORBIDDEN,
        ),
    )
    async def update_equipment(
        equipment_id: UUID,
        payload: EquipmentUpdateIn,
        equipment: Service,
        may_change_secrets: MayChangeSecrets,
    ) -> dict[str, Any]:
        return await equipment.update(
            equipment_id,
            name=payload.name,
            notes=payload.notes or None,
            config=payload.config,
            clear_secrets=payload.clear_secrets,
            may_change_secrets=may_change_secrets,
        )

    @router.delete(
        "/{equipment_id}",
        status_code=204,
        response_class=Response,
        dependencies=writes,
        responses=_responses(EQUIPMENT_NOT_FOUND),
    )
    async def delete_equipment(equipment_id: UUID, equipment: Service) -> Response:
        await equipment.delete(equipment_id)
        return Response(status_code=204)

    @router.post(
        "/{equipment_id}/test",
        response_model=ConnectionTestOut,
        dependencies=writes,
        responses=_responses(
            EQUIPMENT_NOT_FOUND, EQUIPMENT_PROVIDER_UNAVAILABLE, EQUIPMENT_TEST_UNSUPPORTED
        ),
    )
    async def test_equipment(equipment_id: UUID, equipment: Service) -> dict[str, Any]:
        return await equipment.test(equipment_id)

    @router.get(
        "/{equipment_id}/diagnostics",
        response_model=EquipmentDiagnosticsOut,
        responses=_responses(EQUIPMENT_NOT_FOUND),
    )
    async def equipment_diagnostics(
        equipment_id: UUID,
        equipment: Service,
        after: After = None,
        limit: Limit = cfg.diagnostics_limit,
    ) -> dict[str, Any]:
        record = await equipment.record(equipment_id)
        return await equipment.diagnostics(record, after=after, limit=limit)

    @router.get(
        "/{equipment_id}/diagnostics/events",
        response_class=StreamingResponse,
        responses={**_SSE_RESPONSES, **_responses(EQUIPMENT_NOT_FOUND)},
    )
    async def equipment_diagnostics_events(
        equipment_id: UUID,
        equipment: Service,
        recheck: Recheck,
        after: After = None,
        limit: Limit = cfg.diagnostics_limit,
    ) -> StreamingResponse:
        # Read before the response starts: missing equipment answers 404,
        # not a stream that breaks.
        record = await equipment.record(equipment_id)

        async def frames() -> AsyncIterator[ServerSentEvent]:
            cursor = after
            while True:
                snapshot = await equipment.diagnostics(record, after=cursor, limit=limit)
                cursor = snapshot["latest_event_id"]
                yield ServerSentEvent(_encoded(snapshot), event="diagnostics")
                await equipment.state.wait_for_change(
                    record.id, timeout=cfg.stream_refresh_seconds
                )

        return stream(frames(), recheck)

    return router


def _scrubbed(state: dict[str, Any], record: EquipmentRecord) -> dict[str, Any]:
    return scrub_secrets(state, record.secrets.values())


def _encoded(value: Any) -> Any:
    return jsonable_encoder(value)


__all__ = [
    "ConfigFieldOut",
    "ConnectionTestIn",
    "ConnectionTestOut",
    "DEFAULT_DIAGNOSTICS_LIMIT",
    "DiagnosticEventOut",
    "EquipmentCreateIn",
    "EquipmentDiagnosticsOut",
    "EquipmentOut",
    "EquipmentRouterConfig",
    "EquipmentStateOut",
    "EquipmentUpdateIn",
    "FieldOptionOut",
    "FreshnessOut",
    "MAX_DIAGNOSTICS_LIMIT",
    "ProviderManifestOut",
    "create_equipment_router",
]
