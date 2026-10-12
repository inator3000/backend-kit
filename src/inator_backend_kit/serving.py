"""Run the application under uvicorn with a bounded graceful shutdown.

uvicorn waits for every open connection before it runs the lifespan
shutdown, and an open server-sent-events stream never closes by itself. With
uvicorn's default (no bound), a deploy with one browser tab open waits until
Docker kills the container: the stop grace period is added to the downtime,
and the lifespan shutdown (stopping workers, disposing the database pool)
never runs. :func:`serve_app` cancels the remaining connections after
``graceful_shutdown_seconds`` so the shutdown always runs, well inside a
30-second stop grace period.

``uvicorn`` is the application's dependency, imported on the first call.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

DEFAULT_GRACEFUL_SHUTDOWN_SECONDS = 5.0
"""Seconds open connections get after SIGTERM before they are cancelled."""


def serve_app(
    app: Any,
    host: str,
    port: int,
    *,
    graceful_shutdown_seconds: float = DEFAULT_GRACEFUL_SHUTDOWN_SECONDS,
    **uvicorn_options: Any,
) -> None:
    """Run ``app`` (an ASGI app or an ``"module:attribute"`` path) until stopped.

    ``uvicorn_options`` go to ``uvicorn.run`` unchanged, e.g. ``workers=1``.
    """

    if (
        isinstance(graceful_shutdown_seconds, bool)
        or not isinstance(graceful_shutdown_seconds, int | float)
        or not graceful_shutdown_seconds > 0
    ):
        raise ValueError("graceful_shutdown_seconds must be a positive number")
    if "timeout_graceful_shutdown" in uvicorn_options:
        raise TypeError(
            "pass graceful_shutdown_seconds instead of timeout_graceful_shutdown"
        )
    import uvicorn

    uvicorn.run(
        app,
        host=host,
        port=port,
        timeout_graceful_shutdown=graceful_shutdown_seconds,
        **uvicorn_options,
    )


def app_starter(
    app: Any,
    *,
    graceful_shutdown_seconds: float = DEFAULT_GRACEFUL_SHUTDOWN_SECONDS,
    **uvicorn_options: Any,
) -> Callable[[str, int], None]:
    """A ``start_application`` for :func:`run_migration_entrypoint`.

    ``run_migration_entrypoint(runtime, start_application=app_starter("app.main:app"))``
    replaces an application's own ``uvicorn.run`` wrapper.
    """

    def start_application(host: str, port: int) -> None:
        serve_app(
            app,
            host,
            port,
            graceful_shutdown_seconds=graceful_shutdown_seconds,
            **uvicorn_options,
        )

    return start_application


__all__ = ["DEFAULT_GRACEFUL_SHUTDOWN_SECONDS", "app_starter", "serve_app"]
