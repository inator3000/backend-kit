"""The equipment SSE routes, mounted by ``create_equipment_router``.

::

    GET /equipment/status/events               SSE ``status``: every device's state
    GET /equipment/{id}/diagnostics/events     SSE ``diagnostics`` frames

Every frame is built by an :class:`EquipmentService` query that reads the
equipment (and so its secrets) after the state it carries, and masks every
secret the stream has read so far: a key changed while the page is open is
masked in the next frame, and the one it replaced stays masked.
"""

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse

from ..http_error_responses import application_error_responses
from ..sse import ServerSentEvent, event_stream
from .errors import (
    EQUIPMENT_ERROR_CATALOG,
    EQUIPMENT_NOT_FOUND,
    EquipmentErrorRoute,
    EquipmentNotFound,
)
from .service import EquipmentService

MAX_DIAGNOSTICS_LIMIT = 200

_SSE_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "A server-sent event stream",
        "content": {"text/event-stream": {"schema": {"type": "string"}}},
    }
}


@dataclass(frozen=True)
class EquipmentStreams:
    """The stream settings of ``EquipmentRouterConfig``."""

    recheck: Callable[..., Any]
    refresh_seconds: float
    recheck_seconds: float
    max_age_seconds: float | None
    diagnostics_limit: int


def equipment_stream_routes(
    service: Callable[..., EquipmentService], cfg: EquipmentStreams
) -> APIRouter:
    router = APIRouter(route_class=EquipmentErrorRoute)
    Service = Annotated[EquipmentService, Depends(service)]
    Recheck = Annotated[Any, Depends(cfg.recheck)]
    Limit = Annotated[int, Query(ge=1, le=MAX_DIAGNOSTICS_LIMIT)]
    After = Annotated[str | None, Query(max_length=64)]

    def stream(frames: AsyncIterator[ServerSentEvent], recheck: Any) -> StreamingResponse:
        return event_stream(
            frames,
            recheck=recheck,
            recheck_seconds=cfg.recheck_seconds,
            max_age_seconds=cfg.max_age_seconds,
        )

    @router.get("/status/events", response_class=StreamingResponse, responses=_SSE_RESPONSES)
    async def equipment_status_events(equipment: Service, recheck: Recheck) -> StreamingResponse:
        # Only the caller's equipment: the service reads through the
        # caller's unit of work, so another scope's device never appears.
        seen: set[str] = set()
        first = await equipment.status_snapshot(seen=seen)

        async def frames() -> AsyncIterator[ServerSentEvent]:
            snapshot = first
            last: Any = None
            while True:
                encoded = jsonable_encoder(snapshot.items)
                if encoded != last:
                    last = encoded
                    yield ServerSentEvent({"items": encoded}, event="status")
                if snapshot.complete:
                    await equipment.state.wait_for_change(None, timeout=cfg.refresh_seconds)
                snapshot = await equipment.status_snapshot(snapshot.records, seen=seen)

        return stream(frames(), recheck)

    @router.get(
        "/{equipment_id}/diagnostics/events",
        response_class=StreamingResponse,
        responses={
            **_SSE_RESPONSES,
            **application_error_responses(EQUIPMENT_ERROR_CATALOG, EQUIPMENT_NOT_FOUND),
        },
    )
    async def equipment_diagnostics_events(
        equipment_id: UUID,
        equipment: Service,
        recheck: Recheck,
        after: After = None,
        limit: Limit = cfg.diagnostics_limit,
    ) -> StreamingResponse:
        # The first frame is built before the response starts: missing
        # equipment answers 404, not a stream that breaks.
        seen: set[str] = set()
        first = await equipment.diagnostics(equipment_id, after=after, limit=limit, seen=seen)

        async def frames() -> AsyncIterator[ServerSentEvent]:
            snapshot = first
            while True:
                yield ServerSentEvent(jsonable_encoder(snapshot), event="diagnostics")
                await equipment.state.wait_for_change(equipment_id, timeout=cfg.refresh_seconds)
                try:
                    snapshot = await equipment.diagnostics(
                        equipment_id, after=snapshot["latest_event_id"], limit=limit, seen=seen
                    )
                except EquipmentNotFound:
                    return  # deleted while open: the stream ends

        return stream(frames(), recheck)

    return router


__all__ = ["EquipmentStreams", "equipment_stream_routes"]
