"""One log file per session (docs/plan.md Phase 30, docs/system-design/
35-phase-30-session-logs-and-duplicate-logging-design.md §35.2).

Before this, `logs/log_<date>.log` held only the noisy loggers (httpx, the
retrieval line) for every session of the day, and everything else went to
the console only. In Docker that meant the container's console was the only
record, and a day file mixed several sessions together. Now every viva log
record emitted while a session is running is also written to
`logs/log_<date>_session_<session id>.log`, so a report and the log that
explains it can be matched by id.

How a record finds its session: the session id lives in a `ContextVar` that
the Orchestrator sets for the duration of `start()` and `resume()`, and the
Evaluator's worker thread sets for each job (a new thread does not inherit
the context). `SessionLogRouter`, a logging handler on the root logger and on
the loggers that do not propagate, writes each record to the file of the
session in effect, and ignores records outside any session.
"""
from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import logging
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

_current_session: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "viva_log_session", default=None
)

LOG_SUFFIX = ".log"

# A log record carrying this attribute (`extra={TRACEBACK_FILE_ONLY: True}`)
# keeps its traceback in the log files but not on the console, where a
# failure is already shown as one line (Phase 37, docs/system-design/42-
# phase-37-ollama-host-diagnosis-design.md §42.12). cli.py's console formatter
# reads it.
TRACEBACK_FILE_ONLY = "viva_traceback_file_only"


def current_session_id() -> str | None:
    return _current_session.get()


def session_log_filename(session_id: str, today: dt.date) -> str:
    """`log_<YYYY_MM_DD>_session_<id>.log`: the per-day name from Phase 17
    with the session id added."""
    safe_id = "".join(c if c.isalnum() or c in "._-" else "-" for c in session_id)
    return f"log_{today:%Y_%m_%d}_session_{safe_id}{LOG_SUFFIX}"


class SessionLogRouter(logging.Handler):
    """Writes each record to the log file of the session in effect."""

    def __init__(
        self,
        logs_dir: Path,
        formatter: logging.Formatter,
        today: Callable[[], dt.date] = dt.date.today,
    ) -> None:
        super().__init__(level=logging.INFO)
        self.setFormatter(formatter)
        self._logs_dir = logs_dir
        self._today = today
        self._paths: dict[str, Path] = {}
        self._handlers: dict[str, logging.FileHandler] = {}
        # emit() runs under the Handler's own lock; close_session() is called
        # from other threads, so the dict needs its own.
        self._sessions_lock = threading.RLock()

    def path_for(self, session_id: str) -> Path:
        """The session's file. Fixed the first time it is needed, so a session
        that runs past midnight keeps writing to one file."""
        if session_id not in self._paths:
            self._paths[session_id] = self._logs_dir / session_log_filename(
                session_id, self._today()
            )
        return self._paths[session_id]

    def emit(self, record: logging.LogRecord) -> None:
        session_id = current_session_id()
        if session_id is None:
            return
        try:
            with self._sessions_lock:
                handler = self._handlers.get(session_id)
                if handler is None:
                    self._logs_dir.mkdir(parents=True, exist_ok=True)
                    handler = logging.FileHandler(self.path_for(session_id), encoding="utf-8")
                    handler.setFormatter(self.formatter)
                    self._handlers[session_id] = handler
                handler.handle(record)
        except Exception:  # noqa: BLE001 - logging must never break the session
            self.handleError(record)

    def close_session(self, session_id: str) -> None:
        """Close the session's file. A later record for it reopens the same
        file in append mode, so this only frees the descriptor."""
        # Not named `release`: logging.Handler.release() releases its lock.
        with self._sessions_lock:
            handler = self._handlers.pop(session_id, None)
        if handler is not None:
            handler.close()

    def close(self) -> None:
        for session_id in list(self._handlers):
            self.close_session(session_id)
        super().close()


_router: SessionLogRouter | None = None


def install_session_logging(
    logs_dir: Path,
    formatter: logging.Formatter,
    loggers: tuple[logging.Logger, ...],
) -> SessionLogRouter:
    """Attach one router to each of `loggers` (the root logger, plus any
    logger that does not propagate to it)."""
    global _router
    router = SessionLogRouter(logs_dir, formatter)
    for logger in loggers:
        logger.addHandler(router)
    _router = router
    return router


@contextlib.contextmanager
def session_log_context(session_id: str | None, *, release: bool = False) -> Iterator[None]:
    """Mark everything logged inside as belonging to `session_id`.

    `release=True` (the Orchestrator's start/resume, which own a session's
    lifetime) closes the session's file on the way out; the Evaluator's
    per-job contexts leave it open.
    """
    token = _current_session.set(session_id)
    try:
        yield
    finally:
        _current_session.reset(token)
        if release and session_id is not None and _router is not None:
            _router.close_session(session_id)
