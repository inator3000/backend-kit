"""Uvicorn access-log lines without the query string (opt-in).

Search boxes send what a user typed as query parameters, so uvicorn's
default access line (``"GET /api/documents?search=... HTTP/1.1" 200``)
writes those words into the container log, where they outlive the request
and reach whoever reads the logs. The path, method and status stay, which
is what an access log is read for.

Call ``install_query_string_free_access_log()`` once at import time of the
module uvicorn loads (``app.main``), next to ``setup_inator_app()``. The
filter sits on the ``uvicorn.access`` logger, so it applies to every handler
and formatter uvicorn's logging config attaches there. Applications that do
not call it keep uvicorn's default line.

WebSocket handshakes are not covered: uvicorn logs them on ``uvicorn.error``
(``"WebSocket /path?query" [accepted]``) with the query string, so search
terms do not belong in WebSocket URLs.
"""

from __future__ import annotations

import logging

UVICORN_ACCESS_LOGGER = "uvicorn.access"

# uvicorn logs '%s - "%s %s HTTP/%s" %d' with
# (client address, method, path with query, HTTP version, status).
_PATH_ARGUMENT = 2


class QueryStringFreeAccessLog(logging.Filter):
    """Cut the query string from the path of a uvicorn access record."""

    def filter(self, record: logging.LogRecord) -> bool:
        arguments = record.args
        if isinstance(arguments, tuple) and len(arguments) > _PATH_ARGUMENT:
            path = arguments[_PATH_ARGUMENT]
            if isinstance(path, str) and "?" in path:
                record.args = (
                    *arguments[:_PATH_ARGUMENT],
                    path.partition("?")[0],
                    *arguments[_PATH_ARGUMENT + 1 :],
                )
        return True


def install_query_string_free_access_log(
    logger_name: str = UVICORN_ACCESS_LOGGER,
) -> None:
    """Keep query strings out of the access log; calling it again is a no-op."""

    logger = logging.getLogger(logger_name)
    if not any(
        isinstance(existing, QueryStringFreeAccessLog) for existing in logger.filters
    ):
        logger.addFilter(QueryStringFreeAccessLog())


__all__ = [
    "QueryStringFreeAccessLog",
    "UVICORN_ACCESS_LOGGER",
    "install_query_string_free_access_log",
]
