"""Uvicorn access-log lines without query strings and without codes (opt-in).

``setup_inator_app(..., access_log=AccessLogPolicy())`` is the one setting:
every request keeps its line with method, path and status, but the query
string is gone (search words, the ``code`` of a single sign-on callback, of a
password reset and of an invite link) and a path that carries a code shows
the placeholder instead: ``/api/workspace-invites/{code}/accept``,
``/join/{code}``. An application adds its own such paths with
``AccessLogPolicy(secret_paths=("/l/{token}",))``. WebSocket lines, which
uvicorn writes on ``uvicorn.error``, are treated alike.

The older ``install_query_string_free_access_log()`` below only drops the
query string of HTTP requests.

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

That call does not cover WebSocket handshakes: uvicorn logs them on ``uvicorn.error``
(``"WebSocket /path?query" [accepted]``) with the query string, so search
terms do not belong in WebSocket URLs.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

UVICORN_ACCESS_LOGGER = "uvicorn.access"
UVICORN_ERROR_LOGGER = "uvicorn.error"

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


_PLACEHOLDER = re.compile(r"\{[a-z_][a-z0-9_]*(?::path)?\}")
# The page of @inator3000/ui-kit that a workspace invite's link opens.
_UI_KIT_SECRET_PATHS = ("/join/{code}",)


@dataclass(frozen=True, slots=True)
class AccessLogPolicy:
    """What the access log leaves out besides every query string.

    ``secret_paths`` are the application's own paths with a code or token in
    them, the secret segment as a placeholder: ``"/l/{token}"``. What follows
    is kept, so one entry covers the paths below it. A value that may hold a
    ``/`` ends its path as in a route, ``"/by-login/{login:path}"``: all of the
    rest is cut, because uvicorn writes an encoded slash as a plain one. The
    kit's own routes and ui-kit's invite page are always covered.
    """

    secret_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.secret_paths, str):
            raise TypeError("secret_paths must be a tuple of paths")
        for path in self.secret_paths:
            if not path.startswith("/") or _PLACEHOLDER.search(path) is None:
                raise ValueError(
                    "A secret path starts with / and names its secret segment: /l/{token}"
                )
            if ":path}" in path[:-1]:
                raise ValueError("{name:path} takes the rest of the path, so it comes last")


def _secret_path_pattern(template: str) -> re.Pattern[str]:
    """``/l/{token}`` as a pattern whose groups are the text around the secrets."""

    pieces = [f"({re.escape(piece)})" for piece in _PLACEHOLDER.split(template)]
    if template.endswith(":path}"):
        # Nothing follows the last placeholder; it runs to the end of the path.
        return re.compile("[^/]+".join(pieces[:-1]) + ".+()", re.DOTALL)
    return re.compile("[^/]+".join(pieces))


class PrivateAccessLog(logging.Filter):
    """Cut query strings and secret path segments from uvicorn's request lines."""

    def __init__(self, policy: AccessLogPolicy, *, api_prefix: str = "/api") -> None:
        super().__init__()
        templates = (
            f"{api_prefix}/workspace-invites/{{code}}",
            *_UI_KIT_SECRET_PATHS,
            *policy.secret_paths,
        )
        self._secrets = [
            (_secret_path_pattern(template), self._replacement(template))
            for template in templates
        ]
        # DELETE /invites/{code} takes the code itself; /invites/by-id/{id} does not.
        self._secrets.append(
            (re.compile(f"({re.escape(api_prefix)}/invites/)(?!by-id/)[^/]+"), r"\1{code}")
        )

    @staticmethod
    def _replacement(template: str) -> str:
        numbers = iter(range(1, len(template)))
        names = [name.replace(":path", "") for name in _PLACEHOLDER.findall(template)]
        return "".join(f"\\g<{next(numbers)}>{name}" for name in names) + f"\\g<{next(numbers)}>"

    def path(self, path: str) -> str:
        path = path.partition("?")[0]
        for pattern, replacement in self._secrets:
            path = pattern.sub(replacement, path)
        return path

    def filter(self, record: logging.LogRecord) -> bool:
        arguments = record.args
        if not isinstance(arguments, tuple):
            return True
        if record.name == UVICORN_ACCESS_LOGGER:
            position = _PATH_ARGUMENT
        elif isinstance(record.msg, str) and '"WebSocket %s"' in record.msg:
            position = 1
        else:
            return True
        if len(arguments) > position and isinstance(arguments[position], str):
            record.args = (
                *arguments[:position],
                self.path(arguments[position]),
                *arguments[position + 1 :],
            )
        return True


def install_private_access_log(policy: AccessLogPolicy, *, api_prefix: str = "/api") -> None:
    """Apply ``policy`` to uvicorn's loggers, in place of an earlier policy."""

    private = PrivateAccessLog(policy, api_prefix=api_prefix)
    for name in (UVICORN_ACCESS_LOGGER, UVICORN_ERROR_LOGGER):
        logger = logging.getLogger(name)
        for existing in [item for item in logger.filters if isinstance(item, PrivateAccessLog)]:
            logger.removeFilter(existing)
        logger.addFilter(private)


__all__ = [
    "AccessLogPolicy",
    "PrivateAccessLog",
    "QueryStringFreeAccessLog",
    "UVICORN_ACCESS_LOGGER",
    "UVICORN_ERROR_LOGGER",
    "install_private_access_log",
    "install_query_string_free_access_log",
]
