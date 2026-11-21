"""Access-log filtering for requests that are not part of the API surface.

Reyvo serves its API under ``/api/v1``. A bare ``/v1/...`` request (for example
``GET /v1/models``) comes from an OpenAI-compatible client pointed at this
server by mistake. It still receives a 404 - only the access-log line is
dropped, so real traffic stays readable.
"""

from __future__ import annotations

import logging

_PROBE_PREFIX = "/v1/"


class ProbeRequestFilter(logging.Filter):
    """Drop uvicorn access records for ``/v1/*`` probes."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple) or len(args) < 3:
            return True
        path = args[2]
        if not isinstance(path, str):
            return True
        return not (path == "/v1" or path.startswith(_PROBE_PREFIX))


_probe_filter = ProbeRequestFilter()


def install_access_log_filter() -> None:
    """Attach the probe filter to ``uvicorn.access`` exactly once."""

    logger = logging.getLogger("uvicorn.access")
    if _probe_filter not in logger.filters:
        logger.addFilter(_probe_filter)
