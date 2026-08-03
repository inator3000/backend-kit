"""Composition root for the canonical example."""

from fastapi import FastAPI
from inator_backend_kit.errors import ErrorKind
from inator_backend_kit.http_errors import (
    application_error_http_spec,
    install_application_error_handler,
)

from .transport.http.notes import router as notes_router


app = FastAPI(title="Canonical Inator application")
install_application_error_handler(
    app,
    catalog={
        "note.title_conflict": application_error_http_spec(ErrorKind.CONFLICT),
    },
)
app.include_router(notes_router)


__all__ = ["app"]
