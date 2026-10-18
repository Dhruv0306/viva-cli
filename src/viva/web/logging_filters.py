"""Access-log filtering for `viva serve` (docs/plan.md Phase 28,
docs/system-design/33-phase-28-log-and-report-fixes-design.md §33.2).

uvicorn logs every request line verbatim, and the browser UI opens the page
as `/?token=<secret>` and downloads reports from `/api/.../report?...&token=
<secret>`, so the access token ended up in the container log in full. It
also logs the UI's once-a-second state poll, which buried everything else.
"""
from __future__ import annotations

import copy
import logging
import re
from typing import Any

MASK = "***"

_TOKEN_PARAM = re.compile(r"([?&]token=)[^&\s\"']+", re.IGNORECASE)
_STATE_POLL_PATH = re.compile(r"/api/sessions/[^/?]+/state")


class AccessLogFilter(logging.Filter):
    """For the `uvicorn.access` logger, whose record args are
    `(client_addr, method, full_path, http_version, status_code)`.

    Masks the value of any `token=` query parameter, and drops successful
    state-poll requests. A failed poll (any status other than 200) is kept:
    that is information.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not (isinstance(args, tuple) and len(args) == 5):
            return True
        client, method, path, version, status = args
        if not isinstance(path, str):
            return True
        if method == "GET" and status == 200 and _STATE_POLL_PATH.fullmatch(path.split("?")[0]):
            return False
        masked = _TOKEN_PARAM.sub(rf"\1{MASK}", path)
        if masked != path:
            record.args = (client, method, masked, version, status)
        return True


def uvicorn_log_config() -> dict[str, Any]:
    """uvicorn's own default logging config with `AccessLogFilter` added to
    the access logger, so everything else about the log stays as it was."""
    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    config.setdefault("filters", {})["viva_access"] = {
        "()": "viva.web.logging_filters.AccessLogFilter"
    }
    config["loggers"]["uvicorn.access"]["filters"] = ["viva_access"]
    return config
