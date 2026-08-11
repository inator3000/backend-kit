from fastapi import APIRouter

from . import notes


router = APIRouter()
router.include_router(notes.router)
