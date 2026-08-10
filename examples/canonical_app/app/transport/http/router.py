"""Single HTTP router aggregator for the canonical example."""

from fastapi import APIRouter

from . import notes


router = APIRouter()
router.include_router(notes.router)


__all__ = ["router"]
