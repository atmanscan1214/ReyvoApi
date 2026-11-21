from __future__ import annotations

import logging

from reyvo.core.access_log import ProbeRequestFilter, install_access_log_filter


def _access_record(path: str) -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:64627", "GET", path, "1.1", 404),
        None,
    )


def test_probe_requests_are_dropped_from_the_access_log():
    probe = ProbeRequestFilter()

    assert probe.filter(_access_record("/v1/models")) is False
    assert probe.filter(_access_record("/v1/chat/completions")) is False
    assert probe.filter(_access_record("/v1")) is False


def test_real_api_requests_are_kept():
    probe = ProbeRequestFilter()

    assert probe.filter(_access_record("/api/v1/models")) is True
    assert probe.filter(_access_record("/api/v1/contacts?limit=10")) is True
    assert probe.filter(_access_record("/health")) is True


def test_unusual_record_shapes_are_kept():
    probe = ProbeRequestFilter()

    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 0, "no args", None, None)
    assert probe.filter(record) is True


def test_install_access_log_filter_is_idempotent():
    install_access_log_filter()
    install_access_log_filter()

    logger = logging.getLogger("uvicorn.access")
    assert sum(isinstance(item, ProbeRequestFilter) for item in logger.filters) == 1
