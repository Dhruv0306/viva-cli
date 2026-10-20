"""Tests for viva.session_logging (docs/system-design/35-phase-30-session-
logs-and-duplicate-logging-design.md §35.2)."""
from __future__ import annotations

import datetime as dt
import logging
import threading

import pytest

import viva.session_logging as session_logging
from viva.session_logging import (
    SessionLogRouter,
    current_session_id,
    session_log_context,
    session_log_filename,
)

FORMAT = "%(levelname)s %(name)s: %(message)s"


@pytest.fixture
def router(tmp_path):
    handler = SessionLogRouter(tmp_path / "logs", logging.Formatter(FORMAT), today=lambda: dt.date(2026, 10, 17))
    logger = logging.getLogger("viva.test_session_logging")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    session_logging._router = handler
    yield handler, logger, tmp_path / "logs"
    logger.removeHandler(handler)
    handler.close()
    session_logging._router = None


def test_file_name_is_the_per_day_name_with_the_session_id_added():
    assert session_log_filename("a74d3beb362f", dt.date(2026, 10, 17)) == "log_2026_10_17_session_a74d3beb362f.log"


def test_a_hostile_session_id_cannot_leave_the_logs_directory():
    name = session_log_filename("../../etc/passwd", dt.date(2026, 10, 17))

    assert "/" not in name and "\\" not in name
    assert name.startswith("log_2026_10_17_session_")


def test_a_record_inside_a_session_goes_to_that_sessions_file(router):
    handler, logger, logs = router

    with session_log_context("sess1"):
        logger.info("hello from sess1")

    text = (logs / "log_2026_10_17_session_sess1.log").read_text(encoding="utf-8")
    assert "INFO viva.test_session_logging: hello from sess1" in text


def test_a_record_outside_any_session_is_ignored(router):
    handler, logger, logs = router

    logger.info("no session here")

    assert not logs.exists() or list(logs.glob("*")) == []


def test_two_sessions_get_two_files_and_do_not_mix(router):
    handler, logger, logs = router

    with session_log_context("a"):
        logger.info("from a")
    with session_log_context("b"):
        logger.info("from b")

    a = (logs / "log_2026_10_17_session_a.log").read_text(encoding="utf-8")
    b = (logs / "log_2026_10_17_session_b.log").read_text(encoding="utf-8")
    assert "from a" in a and "from b" not in a
    assert "from b" in b and "from a" not in b


def test_the_context_is_restored_on_exit_even_after_an_error(router):
    handler, logger, logs = router

    with pytest.raises(RuntimeError):
        with session_log_context("sess1"):
            raise RuntimeError("boom")

    assert current_session_id() is None


def test_nested_contexts_restore_the_outer_session(router):
    handler, logger, logs = router

    with session_log_context("outer"):
        with session_log_context("inner"):
            assert current_session_id() == "inner"
        assert current_session_id() == "outer"


def test_a_new_thread_does_not_inherit_the_session_and_can_set_its_own(router):
    handler, logger, logs = router
    seen = {}

    def worker():
        seen["before"] = current_session_id()
        with session_log_context("sess1"):
            logger.info("from the worker thread")

    with session_log_context("sess1"):
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()

    assert seen["before"] is None  # threads start with an empty context
    assert "from the worker thread" in (logs / "log_2026_10_17_session_sess1.log").read_text(encoding="utf-8")


def test_releasing_a_session_closes_its_file_and_a_later_record_appends(router):
    handler, logger, logs = router
    with session_log_context("sess1", release=True):
        logger.info("first")
    assert "sess1" not in handler._handlers  # descriptor freed

    with session_log_context("sess1"):
        logger.info("second")

    lines = (logs / "log_2026_10_17_session_sess1.log").read_text(encoding="utf-8").splitlines()
    assert [line.split(": ")[1] for line in lines] == ["first", "second"]  # appended, not truncated


def test_a_session_that_runs_past_midnight_keeps_one_file(tmp_path):
    day = {"now": dt.date(2026, 10, 17)}
    handler = SessionLogRouter(tmp_path, logging.Formatter(FORMAT), today=lambda: day["now"])
    logger = logging.getLogger("viva.test_midnight")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        with session_log_context("sess1"):
            logger.info("before midnight")
            handler.close_session("sess1")
            day["now"] = dt.date(2026, 10, 18)
            logger.info("after midnight")
    finally:
        logger.removeHandler(handler)
        handler.close()

    assert sorted(p.name for p in tmp_path.glob("*.log")) == ["log_2026_10_17_session_sess1.log"]


def test_the_context_manager_without_an_installed_router_just_sets_the_id():
    session_logging._router = None
    with session_log_context("sess1", release=True):
        assert current_session_id() == "sess1"
    assert current_session_id() is None


def test_a_failing_file_does_not_raise_into_the_caller(tmp_path):
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the logs directory should be")
    handler = SessionLogRouter(blocked, logging.Formatter(FORMAT))
    logger = logging.getLogger("viva.test_blocked")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    previous = logging.raiseExceptions
    logging.raiseExceptions = False  # handleError would otherwise print to stderr
    try:
        with session_log_context("sess1"):
            logger.info("must not raise")
    finally:
        logging.raiseExceptions = previous
        logger.removeHandler(handler)
        handler.close()


# -- wiring (CLI configuration, Orchestrator, Evaluator) ----------------------

def test_configure_logging_sends_session_records_to_the_session_file_only(monkeypatch, tmp_path, caplog):
    import viva.cli

    monkeypatch.chdir(tmp_path)
    viva.cli._configure_logging()
    # basicConfig() in _configure_logging is a no-op under pytest (the root
    # logger already has handlers), so the root level is set here, as the
    # real CLI's basicConfig(level=INFO) would have.
    caplog.set_level(logging.INFO)
    noisy = logging.getLogger("viva.questiongen.retrieval")

    noisy.info("outside any session")
    with session_log_context("sess1", release=True):
        noisy.info("inside a session")
        logging.getLogger("viva.orchestrator").info("orchestrator line")

    day = next(p for p in (tmp_path / "logs").glob("log_*.log") if "_session_" not in p.name).read_text(encoding="utf-8")
    session = (next((tmp_path / "logs").glob("log_*_session_sess1.log"))).read_text(encoding="utf-8")
    assert "outside any session" in day and "inside a session" not in day
    assert "inside a session" in session and "outside any session" not in session
    assert "orchestrator line" in session  # not only the noisy loggers


def test_the_duplicates_logger_is_file_only(monkeypatch, tmp_path, capsys):
    import viva.cli

    monkeypatch.chdir(tmp_path)
    viva.cli._configure_logging()

    logging.getLogger("viva.duplicates").info("a detail line")

    assert "a detail line" not in capsys.readouterr().err
    assert logging.getLogger("viva.duplicates").propagate is False


def test_the_evaluator_worker_thread_logs_to_its_sessions_file(tmp_path, monkeypatch):
    """A worker thread does not inherit the Orchestrator's context, so the
    Evaluator sets it per job."""
    from viva.evaluator import Evaluator

    seen = []
    evaluator = Evaluator.__new__(Evaluator)
    evaluator._session_id = "sess1"
    evaluator._queue = __import__("queue").Queue()
    evaluator._run_feedback = lambda item: seen.append(current_session_id())
    evaluator._queue.put("a job")
    evaluator._queue.put(__import__("viva.evaluator", fromlist=["_SENTINEL"])._SENTINEL)

    thread = threading.Thread(target=evaluator._run_worker)
    thread.start()
    thread.join(timeout=5)

    assert seen == ["sess1"]
