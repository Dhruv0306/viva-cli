"""Tests for viva.web.logging_filters (docs/system-design/33-phase-28-log-
and-report-fixes-design.md §33.2)."""
from __future__ import annotations

import io
import logging
import logging.config


from viva.web.logging_filters import MASK, AccessLogFilter, uvicorn_log_config

SECRET = "a-1zMkQTeoubnqgRSXhMu-CGTwipb9C4"


def _record(path: str, status: int = 200, method: str = "GET") -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/%s" %d', ("172.18.0.1:50834", method, path, "1.1", status), None,
    )


def test_a_token_in_the_query_string_is_masked():
    record = _record(f"/?token={SECRET}")

    assert AccessLogFilter().filter(record) is True
    assert SECRET not in record.getMessage()
    assert f'"GET /?token={MASK} HTTP/1.1"' in record.getMessage()


def test_a_token_among_other_parameters_is_masked_and_the_rest_kept():
    record = _record(f"/api/sessions/abc/report?format=md&allow_partial=true&download=true&token={SECRET}")

    AccessLogFilter().filter(record)

    message = record.getMessage()
    assert SECRET not in message
    assert "format=md&allow_partial=true&download=true&token=***" in message


def test_the_parameter_name_is_matched_case_insensitively():
    record = _record(f"/?Token={SECRET}")

    AccessLogFilter().filter(record)

    assert SECRET not in record.getMessage()


def test_a_request_without_a_token_is_left_alone():
    record = _record("/static/app.js")

    assert AccessLogFilter().filter(record) is True
    assert "/static/app.js" in record.getMessage()


def test_successful_state_polls_are_dropped():
    assert AccessLogFilter().filter(_record("/api/sessions/f230dd34a54b/state")) is False


def test_a_failed_state_poll_is_kept():
    assert AccessLogFilter().filter(_record("/api/sessions/f230dd34a54b/state", status=404)) is True
    assert AccessLogFilter().filter(_record("/api/sessions/f230dd34a54b/state", status=401)) is True


def test_other_api_calls_are_not_dropped():
    assert AccessLogFilter().filter(_record("/api/sessions/f230dd34a54b/answer", method="POST")) is True
    assert AccessLogFilter().filter(_record("/api/sessions")) is True


def test_a_record_with_unexpected_args_passes_through():
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, "plain message", None, None)

    assert AccessLogFilter().filter(record) is True


def test_the_filter_is_wired_into_the_real_uvicorn_logging_config():
    """End to end: apply uvicorn's config with our filter and log through
    the real `uvicorn.access` logger; the secret must not reach the output."""
    config = uvicorn_log_config()
    stream = io.StringIO()
    config["handlers"]["access"]["stream"] = stream
    try:
        logging.config.dictConfig(config)
        access = logging.getLogger("uvicorn.access")
        access.info('%s - "%s %s HTTP/%s" %d', "172.18.0.1:1", "GET", f"/?token={SECRET}", "1.1", 200)
        access.info('%s - "%s %s HTTP/%s" %d', "172.18.0.1:1", "GET", "/api/sessions/abc/state", "1.1", 200)
        access.info('%s - "%s %s HTTP/%s" %d', "172.18.0.1:1", "GET", "/static/app.js", "1.1", 200)
    finally:
        logging.getLogger("uvicorn.access").filters.clear()
    output = stream.getvalue()

    assert SECRET not in output
    assert "token=***" in output
    assert "/state" not in output
    assert "/static/app.js" in output


def test_uvicorn_default_logging_config_is_otherwise_unchanged():
    from uvicorn.config import LOGGING_CONFIG

    config = uvicorn_log_config()

    assert config["handlers"] == LOGGING_CONFIG["handlers"]
    assert config["formatters"] == LOGGING_CONFIG["formatters"]
    assert "filters" not in LOGGING_CONFIG["loggers"]["uvicorn.access"]  # ours was added to a copy
