from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import viva.orchestrator as orchestrator_module
import viva.planning as planning_module
from viva.analyzer.models import AnalysisResult, AnalysisStats, ModuleSummary
from viva.classification import ClassificationProvider, NullClassificationProvider
from viva.config import Config
from viva.evaluator import Evaluator
from viva.indexer.models import IndexResult, IndexStats
from viva.ingest.models import ExclusionStats, IngestResult, SampledFile
from viva.orchestrator import (
    Orchestrator,
    SessionAlreadyCompleteError,
    SessionNotFoundError,
    SessionNotResumableError,
)
from viva.questiongen.models import GeneratedQuestion, QuestionPlanItem
from viva.session_logging import TRACEBACK_FILE_ONLY
from viva.storage import SessionStore
from viva.storage.session_store import ANSWERED


class FakeSessionUI:
    """Scripted stand-in for `session_ui.SessionUI` -- no real terminal,
    no threads, so the loop can be tested deterministically (see
    `session_ui.py`'s docstring on why the interface exists)."""

    def __init__(self, answers: list[str]) -> None:
        self._answers = list(answers)
        self.events: list[tuple] = []
        self.summary = None

    def session_started(self, session_id):
        self.events.append(("session_started", session_id))

    def stage_started(self, stage):
        self.events.append(("stage_started", stage))

    def stage_completed(self, stage, detail):
        self.events.append(("stage_completed", stage, detail))

    def stage_progress(self, stage, step, done, total):
        self.events.append(("stage_progress", stage, step, done, total))

    def ask_question(self, question_text, category, question_number):
        self.events.append(("ask", question_number, category))

    def read_answer(self, timer):
        return self._answers.pop(0)

    def time_expired(self):
        self.events.append(("time_expired",))

    def session_complete(self, summary):
        self.summary = summary
        self.events.append(("complete", summary.status))

    def error(self, message):
        self.events.append(("error", message))


def _config(tmp_path, **overrides) -> Config:
    values = dict(
        llm_model="test-model", embedding_model="nomic-embed-text", temperature=0.3,
        ollama_host="http://localhost:11434", viva_duration_minutes=30, max_questions=8,
        max_questions_explicit=True,
        max_followup_depth=1, session_retention_days=7, max_files=500, test_file_quota_pct=10,
        github_token=None, map_reduce_batch_size=8, max_reduce_context_tokens=100_000,
        line_window_size=60, line_window_overlap=15, vector_db_path="./data/chroma",
        top_k_retrieval=5, max_retrieval_distance=None, session_db_path=str(tmp_path / "viva.db"),
        avg_time_per_category_seconds=1, question_similarity_threshold=0.90,
        eval_flush_timeout_seconds=1,
        report_max_items_per_section=10,
        voice_enabled=False, stt_model_size="base", tts_voice="en_US-lessac-medium",
        voice_cache_dir="./data/voice_models", voice_max_answer_seconds=120,
        voice_silence_timeout_seconds=2.5,
        max_concurrent_sessions=5,
    )
    values.update(overrides)
    return Config(**values)


def _fake_ingest_result() -> IngestResult:
    return IngestResult(
        repo_url="https://github.com/owner/repo",
        repo_slug="owner/repo",
        commit_sha="abc123",
        branch="main",
        local_path=Path("/tmp/clone"),
        files_total=2,
        files_analyzed=2,
        sampled_files=[SampledFile(path="a.py", size_bytes=10, module="")],
        excluded_notable=[],
        sampling_note="analyzed 2/2",
        detected_stack=["python"],
        exclusion_stats=ExclusionStats(),
    )


def _fake_analysis_result() -> AnalysisResult:
    return AnalysisResult(
        architecture_summary="A small project.",
        modules=[ModuleSummary(module="core", summary="core module", file_count=1)],
        entry_points=["a.py"],
        test_coverage_present=True,
        analysis_stats=AnalysisStats(files_analyzed=2, ast_parsed=2),
    )


def _fake_plan() -> list[QuestionPlanItem]:
    return [
        QuestionPlanItem(id="q1", category="architecture", target_module=None),
        QuestionPlanItem(id="q2", category="implementation_detail", target_module="core"),
    ]


def _patch_pipeline(monkeypatch, plan=None, grounded=True, reused_collection=False):
    monkeypatch.setattr(orchestrator_module, "ingest_repo", lambda *a, **kw: _fake_ingest_result())
    monkeypatch.setattr(orchestrator_module, "analyze_repo", lambda *a, **kw: _fake_analysis_result())
    monkeypatch.setattr(
        orchestrator_module, "index_repo",
        lambda *a, **kw: IndexResult(
            collection_name="owner--repo-abc123",
            stats=IndexStats(
                files_processed=0 if reused_collection else 2,
                chunks_built=0 if reused_collection else 4,
                reused_existing_collection=reused_collection,
            ),
        ),
    )
    # Patches both module references: orchestrator.py's own (used by
    # _run_planning for the initial plan) and planning.py's separate
    # import (used by compute_replenished_plan, since Phase 22's split --
    # see docs/system-design/27-phase-22-container-resumption-and-
    # planning-split-design.md). Without the second, a real
    # build_coverage_plan() call could fire during replenishment in any
    # test using this fixture, growing the plan unexpectedly past what
    # the test's scripted answers account for.
    def fake_plan(*a, **kw):
        return plan or _fake_plan()

    monkeypatch.setattr(orchestrator_module, "build_coverage_plan", fake_plan)
    monkeypatch.setattr(planning_module, "build_coverage_plan", fake_plan)

    def fake_generate_question(plan_item, *a, **kw):
        if not grounded:
            return None
        return GeneratedQuestion(
            plan_item=plan_item,
            question_text=f"Question about {plan_item.category}?",
            grounding_chunk_ids=["chunk1"],
        )

    monkeypatch.setattr(orchestrator_module, "generate_question", fake_generate_question)


class FakeEmbeddingClient:
    """Deterministic 1-D 'embedding': identical text -> identical vector,
    different text -> (almost certainly) different vector. Good enough
    for tests that don't specifically exercise duplicate-similarity
    logic; tests that do (see test_is_semantic_duplicate_*) construct
    exact vectors directly instead."""

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[float(hash(text) % 100_000)] for text in texts]


def _make_orchestrator(tmp_path, config, ui, classification_provider=None):
    store = SessionStore(str(tmp_path / "viva.db"))
    orch = Orchestrator(
        config=config, session_store=store, ui=ui,
        llm_client=object(), embedding_client=FakeEmbeddingClient(), vector_store=object(),
        # These orchestrator tests exercise the session loop itself, not
        # evaluation (see test_evaluator.py for that) -- a real Evaluator
        # would need a real vector_store/llm_client to back classify(),
        # which none of these fixtures provide. Explicit
        # NullClassificationProvider() default here matches Phase 6's
        # tests' original intent, now that Orchestrator's own default
        # (no classification_provider passed at all) is a real Evaluator.
        classification_provider=classification_provider or NullClassificationProvider(),
    )
    return orch, store


def test_start_runs_full_pipeline_to_complete(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    ui = FakeSessionUI(answers=["answer one", "answer two"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    session_id = orch.start("https://github.com/owner/repo", branch="main")

    record = store.get_session(session_id)
    assert record.status == "COMPLETE"
    assert record.repo_slug == "owner/repo"
    assert record.commit_sha == "abc123"
    assert ui.summary.questions_answered == 2
    assert ui.summary.questions_asked == 2
    assert ("session_started", session_id) in ui.events


def test_start_derives_max_questions_from_session_duration_when_not_explicit(tmp_path, monkeypatch):
    """Regression test: reported via a real 5-minute web-UI session
    against Dhruv0306/throttle4j that still produced a 9-question plan.
    self.config.max_questions had been fixed at process-startup time
    from the .env file's process-wide VIVA_DURATION_MINUTES, and the
    per-session duration_minutes passed to start() never reached
    build_coverage_plan() at all -- see docs/system-design/
    18-phase-13-architecture-tier-questions-design.md §18.7 for the full
    root-cause trace.
    """
    config = _config(tmp_path, viva_duration_minutes=30, max_questions=15, max_questions_explicit=False)
    _patch_pipeline(monkeypatch)
    captured_configs = []

    def spying_build(profile, cfg):
        captured_configs.append(cfg)
        return _fake_plan()

    monkeypatch.setattr(orchestrator_module, "build_coverage_plan", spying_build)
    ui = FakeSessionUI(answers=["a1", "a2"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    orch.start("https://github.com/owner/repo", branch="main", duration_minutes=5)

    # The first call is _run_planning's initial plan build; a second call
    # may follow from _replenish_plan once the 2-item fake plan drains
    # (expected here, since 5 minutes is plenty of unused timer left) --
    # only the first call's ceiling is what this regression is about.
    assert captured_configs[0].max_questions == 2  # 5 // 2, not the process-wide default of 15


def test_start_keeps_explicit_max_questions_regardless_of_session_duration(tmp_path, monkeypatch):
    # An explicit MAX_QUESTIONS pin is a deliberate operator choice and
    # must not be silently overridden just because one particular
    # session asked for a short duration.
    config = _config(tmp_path, viva_duration_minutes=30, max_questions=15, max_questions_explicit=True)
    _patch_pipeline(monkeypatch)
    captured_configs = []

    def spying_build(profile, cfg):
        captured_configs.append(cfg)
        return _fake_plan()

    monkeypatch.setattr(orchestrator_module, "build_coverage_plan", spying_build)
    ui = FakeSessionUI(answers=["a1", "a2"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    orch.start("https://github.com/owner/repo", branch="main", duration_minutes=5)

    assert captured_configs[0].max_questions == 15


def test_start_falls_back_to_config_duration_when_none_given(tmp_path, monkeypatch):
    # No per-call duration_minutes -- falls back to
    # config.viva_duration_minutes for both the timer and the derived
    # max_questions, same as before this fix existed.
    config = _config(tmp_path, viva_duration_minutes=10, max_questions=5, max_questions_explicit=False)
    _patch_pipeline(monkeypatch)
    captured_configs = []

    def spying_build(profile, cfg):
        captured_configs.append(cfg)
        return _fake_plan()

    monkeypatch.setattr(orchestrator_module, "build_coverage_plan", spying_build)
    ui = FakeSessionUI(answers=["a1", "a2"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    orch.start("https://github.com/owner/repo", branch="main")

    assert captured_configs[0].max_questions == 5  # 10 // 2, matching config's own derived default


def test_start_rejects_zero_duration_minutes_before_persisting_a_session(tmp_path, monkeypatch):
    # docs/system-design/19-panel-review-findings-2026-09.md §19.3.1 --
    # duration_minutes or self.config.viva_duration_minutes used to treat
    # an explicit 0 the same as None and silently fall back to the
    # config default. It must now be rejected outright, and rejected
    # before any session row is written.
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    create_session_calls = []
    monkeypatch.setattr(
        store, "create_session",
        lambda *a, **kw: create_session_calls.append((a, kw)),
    )

    with pytest.raises(orchestrator_module.InvalidParametersError):
        orch.start("https://github.com/owner/repo", duration_minutes=0)

    assert create_session_calls == []


def test_start_rejects_negative_duration_minutes_before_persisting_a_session(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    create_session_calls = []
    monkeypatch.setattr(
        store, "create_session",
        lambda *a, **kw: create_session_calls.append((a, kw)),
    )

    with pytest.raises(orchestrator_module.InvalidParametersError):
        orch.start("https://github.com/owner/repo", duration_minutes=-5)

    assert create_session_calls == []


def test_start_rejects_malformed_repo_url_before_persisting_a_session(tmp_path, monkeypatch):
    # docs/system-design/19-panel-review-findings-2026-09.md §19.5.2 --
    # a repo_url that can never clone shouldn't get a session row either.
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    create_session_calls = []
    monkeypatch.setattr(
        store, "create_session",
        lambda *a, **kw: create_session_calls.append((a, kw)),
    )

    with pytest.raises(orchestrator_module.CloneError):
        orch.start("https://attacker.example/x/github.com/owner/repo")

    assert create_session_calls == []


def test_start_still_accepts_none_duration_minutes(tmp_path, monkeypatch):
    # No regression on the existing default-fallback path.
    config = _config(tmp_path, viva_duration_minutes=10)
    _patch_pipeline(monkeypatch)
    ui = FakeSessionUI(answers=["a1", "a2"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    session_id = orch.start("https://github.com/owner/repo")

    record = store.get_session(session_id)
    assert record.duration_seconds == 600.0  # 10 minutes, config default


def test_start_persists_profile_for_resume(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    ui = FakeSessionUI(answers=["a1", "a2"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    session_id = orch.start("https://github.com/owner/repo")

    record = store.get_session(session_id)
    assert record.profile_path is not None
    assert Path(record.profile_path).exists()


def test_reused_collection_reports_reuse_not_zero_chunks(tmp_path, monkeypatch):
    """Regression test for a real-world bug: a second session against the
    same commit correctly reuses the existing Chroma collection
    (index_repo() returns chunks_built=0, reused_existing_collection=True
    -- see indexer/__init__.py), but the original message
    ("0 chunk(s) indexed") read as if indexing had silently failed, even
    though retrieval worked fine off the reused collection. Found running
    `viva start` twice against github.com/Dhruv0306/throttle4j at the same
    commit."""
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch, reused_collection=True)
    ui = FakeSessionUI(answers=["answer one", "answer two"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    orch.start("https://github.com/owner/repo")

    indexing_events = [e for e in ui.events if e[0] == "stage_completed" and e[1] == "Indexing"]
    assert len(indexing_events) == 1
    detail = indexing_events[0][2]
    assert "0 chunk" not in detail
    assert "reus" in detail.lower()


def test_freshly_built_collection_reports_chunk_count(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch, reused_collection=False)
    ui = FakeSessionUI(answers=["answer one", "answer two"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    orch.start("https://github.com/owner/repo")

    indexing_events = [e for e in ui.events if e[0] == "stage_completed" and e[1] == "Indexing"]
    assert indexing_events[0][2] == "4 chunk(s) indexed"


def test_start_marks_session_failed_on_pipeline_error(tmp_path, monkeypatch):
    config = _config(tmp_path)

    def boom(*a, **kw):
        raise RuntimeError("clone exploded")

    monkeypatch.setattr(orchestrator_module, "ingest_repo", boom)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    with pytest.raises(RuntimeError, match="clone exploded"):
        orch.start("https://github.com/owner/repo")

    session_id = store.list_sessions()[0].session_id
    record = store.get_session(session_id)
    assert record.status == "FAILED"
    assert "clone exploded" in record.error_message


@pytest.mark.parametrize(
    ("patched", "stage_words"),
    [
        ("ingest_repo", "cloning and sampling"),
        ("analyze_repo", "analysis"),
        ("index_repo", "indexing"),
    ],
)
def test_setup_failure_is_logged_with_stage_elapsed_time_and_traceback(
    tmp_path, monkeypatch, caplog, patched, stage_words
):
    # Phase 37 (docs/system-design/42-phase-37-ollama-host-diagnosis-design.md
    # §42.10): a setup failure used to be stored and printed but never logged,
    # so a failed session left no exception type, stage or elapsed time.
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)

    def boom(*a, **kw):
        raise TimeoutError("timed out")

    monkeypatch.setattr(orchestrator_module, patched, boom)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    with caplog.at_level(logging.ERROR, logger="viva.orchestrator"):
        with pytest.raises(TimeoutError):
            orch.start("https://github.com/owner/repo")

    session_id = store.list_sessions()[0].session_id
    records = [r for r in caplog.records if r.name == "viva.orchestrator" and r.levelno == logging.ERROR]
    assert len(records) == 1
    message = records[0].getMessage()
    assert session_id in message
    assert stage_words in message
    assert re.search(r"after \d+\.\ds\b", message)
    assert records[0].exc_info is not None
    assert records[0].exc_info[0] is TimeoutError
    # The traceback is for the session file; the console gets the one line.
    assert getattr(records[0], TRACEBACK_FILE_ONLY, False) is True


@pytest.mark.parametrize(
    ("patched", "stage_words"),
    [("analyze_repo", "analysis"), ("index_repo", "indexing")],
)
def test_setup_failure_message_names_the_stage_everywhere_it_is_shown(
    tmp_path, monkeypatch, patched, stage_words
):
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)

    def boom(*a, **kw):
        raise TimeoutError("timed out")

    monkeypatch.setattr(orchestrator_module, patched, boom)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    with pytest.raises(TimeoutError):
        orch.start("https://github.com/owner/repo")

    shown = [e[1] for e in ui.events if e[0] == "error"]
    assert shown == [f"Session setup failed during {stage_words}: timed out"]
    # Stored without the "Session setup failed" prefix, because resuming a
    # failed session wraps it: "failed before completing setup: <stored>".
    stored = store.get_session(store.list_sessions()[0].session_id).error_message
    assert stored == f"timed out (during {stage_words})"


def test_ungrounded_item_is_skipped_not_asked(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch, grounded=False)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    session_id = orch.start("https://github.com/owner/repo")

    record = store.get_session(session_id)
    assert record.status == "COMPLETE"
    assert ui.summary.questions_asked == 0
    assert ui.summary.questions_skipped == 2


def test_ungrounded_item_does_not_block_a_grounded_one_from_being_asked(tmp_path, monkeypatch):
    # docs/system-design/22-phase-16-grading-integrity-observability-
    # design.md §22.2.4 -- proves the "redistribute the question budget"
    # claim rather than just asserting it in a design doc. A plan with
    # one ungrounded item and one grounded one must still ask the
    # grounded question, not stall or end the session on the first
    # SKIPPED_NO_GROUNDING it hits. This didn't have a test before
    # Phase 16 -- SKIPPED_NO_GROUNDING was only exercised at the
    # questiongen-stats/report/SessionStore layers, never through this
    # live loop.
    config = _config(tmp_path)
    _patch_pipeline(
        monkeypatch,
        plan=[
            QuestionPlanItem(id="q1", category="architecture", target_module=None),
            QuestionPlanItem(id="q2", category="implementation_detail", target_module="core"),
        ],
    )

    def fake_generate_question(plan_item, *a, **kw):
        if plan_item.id == "q1":
            return None  # thin/no grounding -- Phase 16's distance filter, or the pre-existing zero-chunk case
        return GeneratedQuestion(
            plan_item=plan_item, question_text="Question about implementation_detail?",
            grounding_chunk_ids=["chunk1"],
        )

    monkeypatch.setattr(orchestrator_module, "generate_question", fake_generate_question)
    ui = FakeSessionUI(answers=["a1"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    session_id = orch.start("https://github.com/owner/repo")

    record = store.get_session(session_id)
    assert record.status == "COMPLETE"
    assert ui.summary.questions_asked == 1
    assert ui.summary.questions_skipped == 1
    plan_items = {item.question_id: item for item in store.get_qa_records(session_id)}
    assert plan_items["q1"].status == "skipped_no_grounding"
    assert plan_items["q2"].status == "answered"


def test_resume_raises_for_unknown_session(tmp_path):
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    orch, _store = _make_orchestrator(tmp_path, config, ui)

    with pytest.raises(SessionNotFoundError):
        orch.resume("does-not-exist")


def test_resume_raises_for_already_complete_session(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    ui = FakeSessionUI(answers=["a1", "a2"])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    session_id = orch.start("https://github.com/owner/repo")

    with pytest.raises(SessionAlreadyCompleteError):
        orch.resume(session_id)


def test_resume_raises_for_session_interrupted_before_in_progress(tmp_path):
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.update_status("sess1", "ANALYZING")  # crashed mid-setup

    with pytest.raises(SessionNotResumableError):
        orch.resume("sess1")


def test_resume_raises_for_failed_session(tmp_path):
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.set_failed("sess1", "clone failed")

    with pytest.raises(SessionNotResumableError):
        orch.resume("sess1")


@pytest.mark.parametrize(
    "status,expected",
    [
        ("INGESTING", False),
        ("ANALYZING", False),
        ("INDEXING", False),
        ("PLANNING", False),
        ("FAILED", False),
        ("COMPLETE", False),
        ("IN_PROGRESS", True),
        ("TIME_EXPIRED", True),
        ("QUESTIONS_EXHAUSTED", True),
        ("FINALIZING_EVALS", True),
        ("SUMMARIZING", True),
    ],
)
def test_is_resumable_matches_what_resume_itself_accepts(tmp_path, status, expected):
    # Regression test: is_resumable() exists specifically so callers like
    # the web UI's session list don't have to duplicate resume()'s own
    # status checks (see is_resumable()'s docstring) -- this test is what
    # keeps that promise honest. It runs the same status through both
    # is_resumable() and an actual orch.resume() call and asserts they
    # agree, so the two can never silently drift apart.
    assert orchestrator_module.is_resumable(status) is expected

    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.update_status("sess1", status)

    if expected:
        # Resumable statuses should get past resume()'s validation and
        # into the live loop (which then immediately raises TimerNotStartedError
        # from FakeSessionUI's stubbed-out read_answer, since this test
        # isn't exercising a real run -- reaching that point is exactly
        # what proves validation didn't reject it).
        with pytest.raises(Exception) as exc_info:  # noqa: PT011 - any exception past validation proves is_resumable() agreed with resume()
            orch.resume("sess1")
        assert not isinstance(
            exc_info.value, (SessionNotFoundError, SessionAlreadyCompleteError, SessionNotResumableError)
        )
    else:
        with pytest.raises((SessionAlreadyCompleteError, SessionNotResumableError)):
            orch.resume("sess1")


def test_resume_continues_pending_items(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    ui = FakeSessionUI(answers=["a1"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    # Simulate a crash right after setup: session reached IN_PROGRESS with
    # a saved profile and plan, but no questions asked yet.
    from viva.profile import ProjectProfile

    profile = ProjectProfile.build(_fake_ingest_result(), _fake_analysis_result())
    profile_path = tmp_path / "sess1-profile.json"
    profile.save(profile_path)

    store.create_session("sess1", "https://github.com/owner/repo", "main", None, 1800)
    store.set_pipeline_artifacts(
        "sess1", repo_slug="owner/repo", commit_sha="abc123",
        collection_name="owner--repo-abc123", profile_path=str(profile_path),
    )
    store.save_plan("sess1", [QuestionPlanItem(id="q1", category="architecture", target_module=None)])
    store.update_status("sess1", "IN_PROGRESS")

    # Deliberately a single-item plan to test resume()'s own plumbing --
    # not exercising Phase 13's replenishment (tested separately).
    monkeypatch.setattr(orch, "_replenish_plan", lambda *a, **kw: False)
    orch.resume("sess1")

    record = store.get_session("sess1")
    assert record.status == "COMPLETE"
    assert ui.summary.questions_answered == 1


def test_resume_reasks_orphaned_unanswered_question(tmp_path, monkeypatch):
    """Regression test for a real-world bug found running `viva resume`
    against an interrupted session on github.com/Dhruv0306/throttle4j:
    the process crashed while a question was displayed, before the
    answer was captured. The old behavior left that question stuck at
    'asked' forever -- resume silently never gave the person a chance to
    answer it, and the summary undercounted (asked=N, answered=N-1) with
    no accounting for the gap.
    """
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    ui = FakeSessionUI(answers=["answer to the orphaned question"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    from viva.profile import ProjectProfile

    profile = ProjectProfile.build(_fake_ingest_result(), _fake_analysis_result())
    profile_path = tmp_path / "sess1-profile.json"
    profile.save(profile_path)

    store.create_session("sess1", "https://github.com/owner/repo", "main", None, 1800)
    store.set_pipeline_artifacts(
        "sess1", repo_slug="owner/repo", commit_sha="abc123",
        collection_name="owner--repo-abc123", profile_path=str(profile_path),
    )
    store.save_plan("sess1", [QuestionPlanItem(id="q1", category="architecture", target_module=None)])
    store.update_status("sess1", "IN_PROGRESS")
    # Simulate the crash: q1 was shown but never answered.
    store.record_question_asked("sess1", "q1", "What does this do?", ["chunk1"])

    # Deliberately a single-item plan to test the orphan-requeue plumbing
    # -- not exercising Phase 13's replenishment (tested separately).
    monkeypatch.setattr(orch, "_replenish_plan", lambda *a, **kw: False)
    orch.resume("sess1")

    record = {r.question_id: r for r in store.get_qa_records("sess1")}["q1"]
    assert record.status == ANSWERED
    assert record.answer_text == "answer to the orphaned question"
    assert ("ask", 1, "architecture") in ui.events  # re-presented, not skipped
    assert ui.summary.questions_asked == 1
    assert ui.summary.questions_answered == 1  # no more asked/answered mismatch
    assert ui.summary.questions_skipped == 0


def test_resume_does_not_regenerate_orphaned_question(tmp_path, monkeypatch):
    """The requeued question's text/grounding were already generated
    before the crash -- resuming shouldn't pay for another LLM call."""
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    generate_calls = []
    original = orchestrator_module.generate_question

    def counting_generate_question(*a, **kw):
        generate_calls.append(1)
        return original(*a, **kw)

    monkeypatch.setattr(orchestrator_module, "generate_question", counting_generate_question)

    ui = FakeSessionUI(answers=["an answer"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    from viva.profile import ProjectProfile

    profile = ProjectProfile.build(_fake_ingest_result(), _fake_analysis_result())
    profile_path = tmp_path / "sess1-profile.json"
    profile.save(profile_path)

    store.create_session("sess1", "https://github.com/owner/repo", "main", None, 1800)
    store.set_pipeline_artifacts(
        "sess1", repo_slug="owner/repo", commit_sha="abc123",
        collection_name="owner--repo-abc123", profile_path=str(profile_path),
    )
    store.save_plan("sess1", [QuestionPlanItem(id="q1", category="architecture", target_module=None)])
    store.update_status("sess1", "IN_PROGRESS")
    store.record_question_asked("sess1", "q1", "Pre-generated question text?", ["chunk1"])

    # Deliberately a single-item plan to isolate the regenerate-vs-reuse
    # check -- not exercising Phase 13's replenishment (tested separately).
    monkeypatch.setattr(orch, "_replenish_plan", lambda *a, **kw: False)
    orch.resume("sess1")

    assert generate_calls == []  # never called -- reused the persisted text
    record = {r.question_id: r for r in store.get_qa_records("sess1")}["q1"]
    assert record.question_text == "Pre-generated question text?"


def test_select_next_item_prefers_non_duplicate_target(tmp_path):
    """Regression test for a real-world bug found running `viva start`
    against github.com/Dhruv0306/throttle4j: two plan items in different
    categories both targeted FixedWindowLimiter, and nothing stopped the
    second from being asked -- producing a near-identical question twice
    in the same session. FR15 (docs/requirements.md): "Track asked
    topics/files to avoid duplicate questioning...".

    This is a preference, not a hard exclusion (see
    _select_next_item's docstring for why an earlier version that
    permanently dropped duplicates caused a worse regression): q3
    (a novel target) should be preferred over q2 (a duplicate of q1's
    target), but q2 must stay 'pending', available if genuinely needed
    later -- not permanently skipped.
    """
    config = _config(tmp_path, avg_time_per_category_seconds=1)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    plan = [
        QuestionPlanItem(id="q1", category="architecture", target_module=None,
                          target_file="FixedWindowLimiter.java"),
        QuestionPlanItem(id="q2", category="implementation_detail", target_module=None,
                          target_file="FixedWindowLimiter.java"),
        QuestionPlanItem(id="q3", category="testing", target_module=None, target_file="Other.java"),
    ]
    store.save_plan("sess1", plan)
    # q1 already asked this session -- same target_file as q2.
    store.record_question_asked("sess1", "q1", "Q1 text", [])

    from viva.timer import AnswerTimer

    timer = AnswerTimer(1800)
    timer.start()
    pending = store.get_pending_plan_items("sess1")

    selected = orch._select_next_item("sess1", pending, timer)

    assert selected.question_id == "q3"  # non-duplicate preferred
    record = {r.question_id: r for r in store.get_qa_records("sess1")}["q2"]
    assert record.status == "pending"  # deprioritized, not dropped


def test_select_next_item_does_not_flag_distinct_targets(tmp_path):
    config = _config(tmp_path, avg_time_per_category_seconds=1)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    plan = [
        QuestionPlanItem(id="q1", category="architecture", target_module=None, target_file="A.java"),
        QuestionPlanItem(id="q2", category="testing", target_module=None, target_file="B.java"),
    ]
    store.save_plan("sess1", plan)
    store.record_question_asked("sess1", "q1", "Q1 text", [])

    from viva.timer import AnswerTimer

    timer = AnswerTimer(1800)
    timer.start()
    pending = store.get_pending_plan_items("sess1")

    selected = orch._select_next_item("sess1", pending, timer)

    assert selected.question_id == "q2"
    record = {r.question_id: r for r in store.get_qa_records("sess1")}["q2"]
    assert record.status == "pending"  # not flagged -- distinct target


def test_select_next_item_prefers_novel_category_but_keeps_repeat_pending(tmp_path):
    """Category-breadth preference (design.md §7) is ordering only, never
    exclusion -- see _select_next_item's docstring for the real-world
    regression (a permanent, one-time collapse decision capped sessions
    at a fixed question count regardless of pacing) that this replaced.
    """
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 60)
    plan = [
        QuestionPlanItem(id="q1", category="implementation_detail", target_module="core"),
        QuestionPlanItem(id="q2", category="implementation_detail", target_module="core", target_file="b.py"),
        QuestionPlanItem(id="q3", category="error_handling", target_module="payments"),
    ]
    store.save_plan("sess1", plan)

    from viva.timer import AnswerTimer

    timer = AnswerTimer(60)
    timer.start()
    pending = store.get_pending_plan_items("sess1")

    selected = orch._select_next_item("sess1", pending, timer)

    assert selected.question_id == "q1"  # first item, nothing asked yet -- no preference difference
    records = {r.question_id: r for r in store.get_qa_records("sess1")}
    assert records["q2"].status == "pending"  # never permanently dropped

    # Once q1 (implementation_detail) is asked, q3 (a novel category)
    # should be preferred over q2 (a repeat of q1's category) -- but q2
    # stays available, not skipped. Both are phase 1 (non-architecture),
    # so this tie-break is the one this test is actually exercising --
    # see test_select_next_item_prefers_architecture_phase_even_when_repeat
    # for the phase-0-always-wins case.
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "answer")
    pending = store.get_pending_plan_items("sess1")
    selected = orch._select_next_item("sess1", pending, timer)
    assert selected.question_id == "q3"
    assert records["q2"].status == "pending"


def test_select_next_item_prefers_architecture_phase_even_when_repeat(tmp_path):
    """Phase 13 (docs/system-design/18-phase-13-architecture-tier-
    questions-design.md §18.4): architecture items must clear before any
    other category is asked, even when the architecture item is itself a
    repeat of an already-asked category and the alternative is a
    completely novel one. This is the ordering fix that actually makes
    "architecture questions first" hold -- build_coverage_plan()'s
    insertion order alone can't guarantee it, since the pre-Phase-13
    tie-break here (novel category beats repeat category) would let a
    never-touched category cut in line the moment one architecture item
    had been asked.
    """
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 60)
    plan = [
        QuestionPlanItem(id="q1", category="architecture", target_module=None, architecture_topic="overview"),
        QuestionPlanItem(id="q2", category="architecture", target_module=None, architecture_topic="pipeline"),
        QuestionPlanItem(id="q3", category="implementation_detail", target_module="core"),
    ]
    store.save_plan("sess1", plan)
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "answer")

    from viva.timer import AnswerTimer

    timer = AnswerTimer(60)
    timer.start()
    pending = store.get_pending_plan_items("sess1")

    selected = orch._select_next_item("sess1", pending, timer)

    # q2 is a repeat of q1's category (architecture) and q3 is a
    # completely novel category -- pre-Phase-13, q3 would win. Now q2
    # wins, because phase 0 (architecture) is the primary sort key.
    assert selected.question_id == "q2"


def test_select_next_item_eventually_asks_repeat_category_when_nothing_novel_left(tmp_path):
    """The real regression: once every distinct category has been
    covered, remaining same-category items must still be selectable --
    the session should keep going until it truly runs out of pending
    items or time, not stop artificially at (category count)."""
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    plan = [
        QuestionPlanItem(id="q1", category="architecture", target_module=None, target_file="a.py"),
        QuestionPlanItem(id="q2", category="architecture", target_module=None, target_file="b.py"),
    ]
    store.save_plan("sess1", plan)
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "answer")

    from viva.timer import AnswerTimer

    timer = AnswerTimer(1800)
    timer.start()
    pending = store.get_pending_plan_items("sess1")

    selected = orch._select_next_item("sess1", pending, timer)

    assert selected is not None
    assert selected.question_id == "q2"  # only option left -- must still be returned, not None


# Phase 26 (docs/system-design/31-phase-26-followups-design.md §31.2):
# replenishment now reads profile.sampled_files to tell single-file modules
# apart, so a bare object() no longer stands in for the profile.
_NO_SAMPLED_FILES_PROFILE = SimpleNamespace(sampled_files=[])


def test_replenish_plan_extends_and_returns_true(tmp_path, monkeypatch):
    """Phase 13 (docs/system-design/18-phase-13-architecture-tier-
    questions-design.md §18.5): build_coverage_plan() returning a longer
    plan than what's already persisted means there's real new coverage
    -- _replenish_plan() must persist it and report success."""
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", [
        QuestionPlanItem(id="q1", category="architecture", target_module=None, architecture_topic="overview"),
        QuestionPlanItem(id="q2", category="implementation_detail", target_module="core"),
    ])

    monkeypatch.setattr(
        planning_module, "build_coverage_plan",
        lambda *a, **kw: [
            QuestionPlanItem(id="q1", category="architecture", target_module=None, architecture_topic="overview"),
            QuestionPlanItem(id="q2", category="implementation_detail", target_module="core"),
            QuestionPlanItem(id="q3", category="architecture", target_module=None, architecture_topic="security"),
        ],
    )

    result = orch._replenish_plan("sess1", profile=_NO_SAMPLED_FILES_PROFILE)

    assert result is True
    pending_ids = {p.question_id for p in store.get_pending_plan_items("sess1")}
    assert "q3" in pending_ids


def test_replenish_plan_returns_false_when_nothing_new(tmp_path, monkeypatch):
    """A repo that's already fully covered -- build_coverage_plan()
    returns no more than what's already persisted even with a higher
    ceiling. Must report failure so the caller can end the session for
    good, rather than retrying the same or a higher ceiling forever."""
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    existing_plan = [
        QuestionPlanItem(id="q1", category="architecture", target_module=None, architecture_topic="overview"),
    ]
    store.save_plan("sess1", existing_plan)

    monkeypatch.setattr(planning_module, "build_coverage_plan", lambda *a, **kw: existing_plan)

    result = orch._replenish_plan("sess1", profile=_NO_SAMPLED_FILES_PROFILE)

    assert result is False


def test_replenish_plan_does_not_duplicate_already_persisted_items(tmp_path, monkeypatch):
    """save_plan()'s INSERT OR IGNORE (storage/session_store.py) is what
    makes re-saving the whole rebuilt plan safe -- confirms it actually
    behaves that way for a replenishment call specifically, not just for
    the follow-up-item case it was originally written for."""
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    q1 = QuestionPlanItem(id="q1", category="architecture", target_module=None, architecture_topic="overview")
    store.save_plan("sess1", [q1])
    store.record_question_asked("sess1", "q1", "Original question text?", ["chunk1"])

    monkeypatch.setattr(
        planning_module, "build_coverage_plan",
        lambda *a, **kw: [q1, QuestionPlanItem(id="q2", category="implementation_detail", target_module="core")],
    )

    orch._replenish_plan("sess1", profile=_NO_SAMPLED_FILES_PROFILE)

    records = store.get_qa_records("sess1")
    assert len([r for r in records if r.question_id == "q1"]) == 1
    assert {r.question_id for r in records} == {"q1", "q2"}
    # q1's already-recorded question text must survive the re-save untouched.
    assert next(r for r in records if r.question_id == "q1").question_text == "Original question text?"


def test_live_session_replenishes_instead_of_ending_early(tmp_path, monkeypatch):
    """End-to-end: a plan that runs out before the timer does must not
    end the session at QUESTIONS_EXHAUSTED -- it should ask more
    questions instead, as long as build_coverage_plan() keeps returning
    genuinely new coverage."""
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch, plan=[QuestionPlanItem(id="q1", category="architecture", target_module=None)])
    ui = FakeSessionUI(answers=["a1", "a2", "a3"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    call_count = {"n": 0}

    def growing_plan(*a, **kw):
        call_count["n"] += 1
        # Each replenishment adds one more item, up to 3 total, then the
        # profile is "exhausted" -- growth must stop somewhere, or this
        # test would hang forever chasing an ever-growing plan.
        n = min(call_count["n"], 3)
        return [
            QuestionPlanItem(id=f"q{i}", category="architecture", target_module=None, architecture_topic=f"topic{i}")
            for i in range(1, n + 1)
        ]

    # Serves both the initial plan build (_run_planning, orchestrator.py's
    # own build_coverage_plan reference) and every replenishment call
    # (planning.compute_replenished_plan's separate reference to the same
    # function, post-Phase-22 split) -- both need patching, since each
    # module holds its own name binding.
    monkeypatch.setattr(orchestrator_module, "build_coverage_plan", growing_plan)
    monkeypatch.setattr(planning_module, "build_coverage_plan", growing_plan)

    session_id = orch.start("https://github.com/owner/repo", branch="main", duration_minutes=30)

    record = store.get_session(session_id)
    assert record.status == "COMPLETE"
    assert ui.summary.questions_answered == 3  # grew past the original single-item plan


def test_live_session_ends_exhausted_when_replenishment_finds_nothing(tmp_path, monkeypatch):
    """The termination guard: once a replenishment attempt returns no
    new coverage, the session must end at QUESTIONS_EXHAUSTED rather
    than retrying forever for the rest of the timer. (The persisted
    final status is always COMPLETE by the time _run_live_session
    returns -- FINALIZING_EVALS/SUMMARIZING/COMPLETE run unconditionally
    after the loop breaks -- so this spies on the intermediate
    update_status() calls to confirm which exit path was actually
    taken, rather than asserting on the final status.)
    """
    config = _config(tmp_path, viva_duration_minutes=30)  # plenty of time left
    fixed_plan = [QuestionPlanItem(id="q1", category="architecture", target_module=None)]
    _patch_pipeline(monkeypatch, plan=fixed_plan)
    ui = FakeSessionUI(answers=["a1"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    statuses_seen = []
    original_update_status = store.update_status

    def spying_update_status(session_id, status):
        statuses_seen.append(status)
        original_update_status(session_id, status)

    monkeypatch.setattr(store, "update_status", spying_update_status)

    # build_coverage_plan always returns the same single item -- nothing
    # new is ever available, so replenishment must give up after one try.
    # Both module references need patching -- see the comment in
    # test_live_session_replenishes_instead_of_ending_early above.
    monkeypatch.setattr(orchestrator_module, "build_coverage_plan", lambda *a, **kw: fixed_plan)
    monkeypatch.setattr(planning_module, "build_coverage_plan", lambda *a, **kw: fixed_plan)

    orch.start("https://github.com/owner/repo", branch="main", duration_minutes=30)

    assert "QUESTIONS_EXHAUSTED" in statuses_seen
    assert "TIME_EXPIRED" not in statuses_seen
    assert ui.summary.questions_answered == 1



class _AlwaysPartialProvider(ClassificationProvider):
    def classify(self, question_id, answer_text):
        return "partial"


class _SpyClassificationProvider(ClassificationProvider):
    """Records lifecycle-hook calls so orchestrator wiring can be
    verified directly, rather than only inferring "didn't crash" from
    NullClassificationProvider's no-ops (docs/system-design/
    12-phase-7-evaluator-design.md §12.2/§12.6)."""

    def __init__(self):
        self.bind_calls = []
        self.requeue_calls = 0
        self.flush_calls = []

    def classify(self, question_id, answer_text):
        return None

    def bind_session(self, session_id, collection_name):
        self.bind_calls.append((session_id, collection_name))

    def requeue_unfinished(self):
        self.requeue_calls += 1

    def flush(self, timeout):
        self.flush_calls.append(timeout)


class _SlowClassificationProvider(ClassificationProvider):
    """`classify()` sleeps for a measurable duration before returning --
    simulates a real (local, potentially slow) LLM classification call,
    without needing a real Evaluator/LLM client wired up."""

    def __init__(self, sleep_seconds: float) -> None:
        self.sleep_seconds = sleep_seconds
        self.call_count = 0

    def classify(self, question_id, answer_text):
        self.call_count += 1
        time.sleep(self.sleep_seconds)
        return None


class _TimerSnapshottingUI(FakeSessionUI):
    """Same as FakeSessionUI, but records `timer.remaining()` at every
    `read_answer()` call -- used to observe whether time spent between
    two questions (classification, question generation) leaked into the
    person's answer-time budget."""

    def __init__(self, answers):
        super().__init__(answers)
        self.remaining_snapshots: list[float] = []

    def read_answer(self, timer):
        self.remaining_snapshots.append(timer.remaining())
        return super().read_answer(timer)


def test_classification_latency_is_excluded_from_the_answer_timer(tmp_path, monkeypatch):
    # Regression test, reported from real use via the web UI (whose
    # countdown made this newly visible): classify() -- a real,
    # synchronous LLM call made directly in the live loop
    # (_maybe_queue_followup) -- must not count against the person's
    # timed session, same as generate_question()'s latency already
    # doesn't (FR17/FR24). It wasn't wrapped in timer.excluding(), so
    # real time spent classifying an answer silently ate into the next
    # question's remaining time budget, every single question.
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    slow_classifier = _SlowClassificationProvider(sleep_seconds=0.6)
    ui = _TimerSnapshottingUI(["a1", "a2"])
    orch, _store = _make_orchestrator(tmp_path, config, ui, classification_provider=slow_classifier)

    orch.start("https://github.com/owner/repo")

    assert slow_classifier.call_count == 2
    assert len(ui.remaining_snapshots) == 2
    drop = ui.remaining_snapshots[0] - ui.remaining_snapshots[1]
    # Only near-instant fake generate_question/embedding calls and
    # trivial bookkeeping separate the two read_answer() calls --
    # classify()'s 0.6s sleep must not show up in this drop if it's
    # correctly excluded.
    #
    # This test itself caught a real bug, not just CI jitter: a first
    # attempt to fix flakiness here (widening 0.3s/0.15 to 0.6s/0.3, a
    # pure margin bump) still failed on real Windows CI at drop=0.563 --
    # essentially the *entire* injected sleep leaking through, which a
    # scheduling-jitter explanation doesn't fit. Root cause:
    # record_question_asked()/record_answer() in orchestrator.py do a
    # real SQLite UPDATE + commit() (fsync on commit) and weren't
    # wrapped in timer.excluding(), unlike every LLM call in the same
    # loop -- an oversight when FR17/FR24's exclusion policy was applied
    # to LLM latency but never extended to this bookkeeping I/O. SQLite
    # commit-fsync latency spikes are well documented on Windows CI,
    # explaining both the magnitude and why it wasn't caught on faster
    # local hardware. Fixed at the source (both calls now wrapped);
    # threshold tightened back down accordingly -- it no longer needs to
    # accommodate a potentially-unbounded fsync stall, just ordinary
    # per-iteration overhead (a SELECT query, in-memory ranking, general
    # Python overhead), while still keeping real margin above that for
    # residual CI jitter.
    assert drop < 0.2


class _SlowAskQuestionUI(_TimerSnapshottingUI):
    """Same as _TimerSnapshottingUI, but ask_question() itself sleeps --
    stands in for a voice-enabled SessionUI spending real time
    synthesizing and playing the question aloud before the person starts
    answering (design doc §16.4)."""

    def __init__(self, answers, sleep_seconds: float) -> None:
        super().__init__(answers)
        self.sleep_seconds = sleep_seconds

    def ask_question(self, question_text, category, question_number):
        time.sleep(self.sleep_seconds)
        super().ask_question(question_text, category, question_number)


def test_ask_question_latency_is_excluded_from_the_answer_timer(tmp_path, monkeypatch):
    # Regression test for the same class of bug
    # test_classification_latency_is_excluded_from_the_answer_timer
    # guards against, extended to Phase 11's voice mode
    # (docs/system-design/16-phase-11-voice-io-design.md §16.4): a
    # voice-enabled SessionUI can spend several real seconds
    # synthesizing and playing a question aloud inside ask_question(),
    # before the person has started answering at all. That must not
    # count against their answering time, same as generate_question()'s
    # and classify()'s latency already don't.
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    ui = _SlowAskQuestionUI(["a1", "a2"], sleep_seconds=0.6)
    orch, _store = _make_orchestrator(tmp_path, config, ui)

    orch.start("https://github.com/owner/repo")

    assert len(ui.remaining_snapshots) == 2
    drop = ui.remaining_snapshots[0] - ui.remaining_snapshots[1]
    # Only the second ask_question()'s 0.6s "speaking" sleep, plus
    # near-instant fake generate_question/embedding calls and trivial
    # bookkeeping, separate the two read_answer() calls -- the sleep
    # must not show up in this drop if it's correctly excluded.
    # Threshold matches test_classification_latency_is_excluded_from_
    # the_answer_timer's -- see that test's comment for the real bug
    # this one caught on Windows CI (an unexcluded SQLite commit/fsync
    # in record_question_asked()/record_answer(), not scheduling jitter,
    # observed leaking drop=0.563 through a then-0.3 threshold -- fixed
    # at the source, both calls now wrapped in timer.excluding()).
    assert drop < 0.2


def test_session_store_write_latency_is_excluded_from_the_answer_timer(tmp_path, monkeypatch):
    # Deterministic regression test for the real bug found via
    # test_ask_question_latency_is_excluded_from_the_answer_timer's
    # Windows CI flakiness (see that test's comment for the full story):
    # record_question_asked()/record_answer() do a real SQLite
    # UPDATE + commit() (fsync on commit), and weren't wrapped in
    # timer.excluding() -- unlike every LLM call in the same loop. A
    # slow disk (or, concretely, Windows CI's well-documented SQLite
    # commit-fsync latency spikes) meant this bookkeeping write could
    # eat directly into the person's answering time. This test doesn't
    # rely on real, incidental I/O slowness the way the other two do --
    # it patches record_question_asked() itself to sleep, so it fails
    # deterministically against pre-fix code rather than only
    # occasionally, on a slow enough CI runner.
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    ui = _TimerSnapshottingUI(["a1", "a2"])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    real_record_question_asked = store.record_question_asked

    def slow_record_question_asked(*args, **kwargs):
        time.sleep(0.6)
        return real_record_question_asked(*args, **kwargs)

    monkeypatch.setattr(store, "record_question_asked", slow_record_question_asked)

    orch.start("https://github.com/owner/repo")

    assert len(ui.remaining_snapshots) == 2
    drop = ui.remaining_snapshots[0] - ui.remaining_snapshots[1]
    # Same threshold and reasoning as the two tests above -- the 0.6s
    # sleep injected directly into record_question_asked() must not show
    # up here if it's correctly excluded.
    assert drop < 0.2


def test_summarizing_forces_stray_evals_to_needs_review(tmp_path):
    """docs/system-design/13-phase-8-report-design.md §13.3: even though
    Evaluator.flush()'s bounded timeout should already leave every
    answered qa_record at a terminal eval_status, SUMMARIZING guards
    against it anyway -- an answered record still stuck at
    'classified'/'feedback_pending' (e.g. a stub/broken
    ClassificationProvider that never finalizes) must not silently reach
    COMPLETE un-terminal, since ReportBuilder/FR27 rely on that
    guarantee.
    """
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan(
        "sess1",
        [
            QuestionPlanItem(id="q1", category="architecture", target_module=None),
            QuestionPlanItem(id="q2", category="testing", target_module=None),
        ],
    )
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "an answer")
    store.set_eval_feedback_pending("sess1", "q1")

    store.record_question_asked("sess1", "q2", "Q2 text", [])
    store.record_answer("sess1", "q2", "another answer")
    store.set_eval_complete("sess1", "q2", '{"classification": "correct"}', needs_review=False)

    orch._finalize_stray_evals("sess1")

    records = {r.question_id: r for r in store.get_qa_records("sess1")}
    assert records["q1"].eval_status == "needs_review"  # forced, was stuck
    assert records["q2"].eval_status == "complete"  # already terminal, untouched


def test_start_binds_and_flushes_the_classification_provider(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    ui = FakeSessionUI(answers=["answer one", "answer two"])
    spy = _SpyClassificationProvider()
    orch, store = _make_orchestrator(tmp_path, config, ui, classification_provider=spy)

    session_id = orch.start("https://github.com/owner/repo")

    record = store.get_session(session_id)
    assert spy.bind_calls == [(session_id, record.collection_name)]
    assert spy.requeue_calls == 1  # harmless no-op on start(), see _run_live_session
    assert spy.flush_calls == [config.eval_flush_timeout_seconds]


def test_resume_requeues_unfinished_evaluation_work(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    ui = FakeSessionUI(answers=["answer one", "answer two"])
    spy = _SpyClassificationProvider()
    orch, store = _make_orchestrator(tmp_path, config, ui, classification_provider=spy)
    session_id = orch.start("https://github.com/owner/repo")
    spy.requeue_calls = 0  # reset -- only interested in the resume() call now

    # start() already ran the session to COMPLETE; force it back to a
    # resumable status to exercise resume()'s path specifically, same
    # trick other resume tests in this file use.
    store.update_status(session_id, "IN_PROGRESS")

    ui2 = FakeSessionUI(answers=[])
    orch2, _store2 = _make_orchestrator(tmp_path, config, ui2, classification_provider=spy)
    orch2.resume(session_id)

    assert spy.requeue_calls == 1


def test_null_classification_provider_never_queues_followup_via_maybe_queue(tmp_path):
    """The FR14 branch stays unreachable end-to-end with the null
    provider injected, same as Phase 6."""
    config = _config(tmp_path, max_followup_depth=1)
    ui = FakeSessionUI(answers=[])
    store = SessionStore(str(tmp_path / "viva.db"))
    orch = Orchestrator(
        config=config, session_store=store, ui=ui,
        llm_client=object(), embedding_client=object(), vector_store=object(),
        classification_provider=NullClassificationProvider(),
    )
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    item = QuestionPlanItem(id="q1", category="architecture", target_module=None)
    store.save_plan("sess1", [item])
    store.record_question_asked("sess1", "q1", "text", [])
    record = store.get_qa_record("sess1", "q1")

    orch._maybe_queue_followup("sess1", record, "an answer")

    pending_ids = {r.question_id for r in store.get_pending_plan_items("sess1")}
    assert pending_ids == set()  # no follow-up queued


def test_maybe_queue_followup_adds_item_when_classification_available(tmp_path):
    config = _config(tmp_path, max_followup_depth=1)
    ui = FakeSessionUI(answers=[])
    store = SessionStore(str(tmp_path / "viva.db"))
    orch = Orchestrator(
        config=config, session_store=store, ui=ui,
        llm_client=object(), embedding_client=object(), vector_store=object(),
        classification_provider=_AlwaysPartialProvider(),
    )
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    item = QuestionPlanItem(id="q1", category="architecture", target_module=None)
    store.save_plan("sess1", [item])
    store.record_question_asked("sess1", "q1", "text", [])
    qa_row = {r.question_id: r for r in store.get_qa_records("sess1")}["q1"]

    orch._maybe_queue_followup("sess1", qa_row, "a weak answer")

    pending_ids = {r.question_id for r in store.get_pending_plan_items("sess1")}
    assert "q1_f1" in pending_ids


def test_maybe_queue_followup_preserves_architecture_topic(tmp_path):
    # Real bug, caught live: a follow-up to an architecture question was
    # silently created with architecture_topic=None regardless of the
    # parent's real topic, violating QuestionPlanItem's own documented
    # invariant ("set if and only if category == 'architecture'"). Every
    # such follow-up then issued retrieval.py's generic, topic-less
    # architecture query -- identical every time, regardless of which
    # topic the follow-up was supposed to dig into -- producing
    # duplicate or near-duplicate questions across a session.
    config = _config(tmp_path, max_followup_depth=1)
    ui = FakeSessionUI(answers=[])
    store = SessionStore(str(tmp_path / "viva.db"))
    orch = Orchestrator(
        config=config, session_store=store, ui=ui,
        llm_client=object(), embedding_client=object(), vector_store=object(),
        classification_provider=_AlwaysPartialProvider(),
    )
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    item = QuestionPlanItem(
        id="q1", category="architecture", target_module=None, architecture_topic="security",
    )
    store.save_plan("sess1", [item])
    store.record_question_asked("sess1", "q1", "text", [])
    qa_row = {r.question_id: r for r in store.get_qa_records("sess1")}["q1"]

    orch._maybe_queue_followup("sess1", qa_row, "a weak answer")

    followup_row = {r.question_id: r for r in store.get_qa_records("sess1")}["q1_f1"]
    assert followup_row.architecture_topic == "security"


def test_maybe_queue_followup_respects_max_depth(tmp_path):
    config = _config(tmp_path, max_followup_depth=1)
    ui = FakeSessionUI(answers=[])
    store = SessionStore(str(tmp_path / "viva.db"))
    orch = Orchestrator(
        config=config, session_store=store, ui=ui,
        llm_client=object(), embedding_client=object(), vector_store=object(),
        classification_provider=_AlwaysPartialProvider(),
    )
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    item = QuestionPlanItem(id="q1", category="architecture", target_module=None)
    store.save_plan("sess1", [item])
    store.record_question_asked("sess1", "q1", "text", [])
    qa_row = {r.question_id: r for r in store.get_qa_records("sess1")}["q1"]

    orch._maybe_queue_followup("sess1", qa_row, "weak")  # depth 0 -> 1, allowed
    followup_row = {r.question_id: r for r in store.get_qa_records("sess1")}["q1_f1"]
    orch._maybe_queue_followup("sess1", followup_row, "still weak")  # depth 1 already at max

    ids = {r.question_id for r in store.get_qa_records("sess1")}
    assert ids == {"q1", "q1_f1"}  # no q1_f2 -- max_followup_depth honored


def test_null_classification_provider_always_returns_none(tmp_path):
    """NullClassificationProvider's own behavior, tested directly --
    Phase 6's real Orchestrator default, still available for injection
    (e.g. these dedup/session-loop tests, which don't want a real
    Evaluator's vector_store/llm_client requirements)."""
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=["weak answer", "weak answer"])
    store = SessionStore(str(tmp_path / "viva.db"))
    orch = Orchestrator(
        config=config, session_store=store, ui=ui,
        llm_client=object(), embedding_client=object(), vector_store=object(),
        classification_provider=NullClassificationProvider(),
    )
    assert orch.classification_provider.classify("q1", "anything") is None


def test_orchestrator_defaults_to_a_real_evaluator(tmp_path):
    """Phase 7 (docs/system-design/12-phase-7-evaluator-design.md §12.2):
    the real Evaluator is now the Orchestrator's default when no
    classification_provider is injected, not NullClassificationProvider."""
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    store = SessionStore(str(tmp_path / "viva.db"))
    orch = Orchestrator(
        config=config, session_store=store, ui=ui,
        llm_client=object(), embedding_client=object(), vector_store=object(),
    )
    assert isinstance(orch.classification_provider, Evaluator)


def test_small_repo_does_not_prematurely_exhaust_plan(tmp_path):
    """Regression test for a real-world bug found running 'viva start'
    against github.com/Dhruv0306/throttle4j with --duration 8: a small
    repo has far fewer distinct files than planned questions, so multiple
    categories necessarily target the same file. The FR15 fix (previous
    patch) treated 'same target file, any category' as a permanent skip,
    which on a small repo caused most of an 8-question plan to be dropped
    after only 2 questions -- asked=2, skipped=6, session COMPLETE with
    75% of the plan never even attempted, even though ~7 minutes of the
    8-minute budget remained.
    """
    config = _config(tmp_path, avg_time_per_category_seconds=180)
    ui = FakeSessionUI(answers=["a"] * 8)
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 480)
    # Mirrors throttle4j: only 3 distinct files, 5 categories, 8 items --
    # by pigeonhole, several categories must share a target file.
    plan = [
        QuestionPlanItem(id="q1", category="architecture", target_module=None, target_file="A.java"),
        QuestionPlanItem(id="q2", category="implementation_detail", target_module=None, target_file="A.java"),
        QuestionPlanItem(id="q3", category="testing", target_module=None, target_file="B.java"),
        QuestionPlanItem(id="q4", category="edge_case", target_module=None, target_file="B.java"),
        QuestionPlanItem(id="q5", category="historical_rationale", target_module=None, target_file="C.java"),
        QuestionPlanItem(id="q6", category="architecture", target_module=None, target_file="C.java"),
        QuestionPlanItem(id="q7", category="implementation_detail", target_module=None, target_file="B.java"),
        QuestionPlanItem(id="q8", category="testing", target_module=None, target_file="A.java"),
    ]
    store.save_plan("sess1", plan)

    from viva.timer import AnswerTimer

    timer = AnswerTimer(480)
    timer.start()

    # Simulate asking q1 (A.java) and q3 (B.java), same as the real run.
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "a")
    store.record_question_asked("sess1", "q3", "Q3 text", [])
    store.record_answer("sess1", "q3", "a")

    pending = store.get_pending_plan_items("sess1")
    selected = orch._select_next_item("sess1", pending, timer)

    # Every remaining item duplicates an already-asked file (A or B) except
    # q5/q6 (C.java) -- the fix should still select one of those, not
    # give up because a *majority* of items happen to duplicate.
    assert selected is not None
    assert selected.question_id in ("q5", "q6")


def test_falls_back_to_duplicate_target_rather_than_ending_session(tmp_path):
    """The sharper version of the above: a repo small enough that
    *every* remaining plan item duplicates an already-asked file. The
    old (buggy) behavior marked all of them skipped_duplicate_target and
    gave up, ending the session with time and pending questions still
    left. The fix must still pick one rather than returning None."""
    config = _config(tmp_path, avg_time_per_category_seconds=180)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 480)
    plan = [
        QuestionPlanItem(id="q1", category="architecture", target_module=None, target_file="A.java"),
        QuestionPlanItem(id="q2", category="implementation_detail", target_module=None, target_file="A.java"),
        QuestionPlanItem(id="q3", category="testing", target_module=None, target_file="B.java"),
    ]
    store.save_plan("sess1", plan)
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "a")
    store.record_question_asked("sess1", "q3", "Q3 text", [])
    store.record_answer("sess1", "q3", "a")
    # Only q2 remains, and it duplicates q1's target (A.java) -- there is
    # no non-duplicate alternative left at all.

    from viva.timer import AnswerTimer

    timer = AnswerTimer(480)
    timer.start()
    pending = store.get_pending_plan_items("sess1")

    selected = orch._select_next_item("sess1", pending, timer)

    assert selected is not None
    assert selected.question_id == "q2"
    # It was not permanently dropped -- still asked, just deprioritized.
    record = {r.question_id: r for r in store.get_qa_records("sess1")}["q2"]
    assert record.status == "pending"


def test_collapse_does_not_permanently_cap_session_regardless_of_pace(tmp_path):
    """Regression test for a real-world bug: two real sessions against
    github.com/Dhruv0306/throttle4j, run with --duration 8 and
    --duration 10 respectively, both stopped at exactly 5 of 8 planned
    questions -- identical outcome despite the 2-minute difference in
    budget. Root cause: with the default AVG_TIME_PER_CATEGORY_SECONDS
    (180s) and 5 planned categories, budget_needed = 5*180 = 900s (15
    minutes) is already greater than either --duration, so the collapse
    check fires on the very FIRST selection (before anything is asked)
    and permanently marks every 'extra' item skipped -- locking in
    exactly 5 survivors regardless of how fast the person actually
    answers or how much real time is left afterward.
    """
    config = _config(tmp_path, avg_time_per_category_seconds=180)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 480)
    # 5 categories, 8 items -- mirrors the real plan shape.
    plan = [
        QuestionPlanItem(id="q1", category="architecture", target_module=None, target_file="A.java"),
        QuestionPlanItem(id="q2", category="implementation_detail", target_module=None, target_file="B.java"),
        QuestionPlanItem(id="q3", category="testing", target_module=None, target_file="C.java"),
        QuestionPlanItem(id="q4", category="edge_case", target_module=None, target_file="D.java"),
        QuestionPlanItem(id="q5", category="historical_rationale", target_module=None, target_file="E.java"),
        QuestionPlanItem(id="q6", category="architecture", target_module=None, target_file="F.java"),
        QuestionPlanItem(id="q7", category="implementation_detail", target_module=None, target_file="G.java"),
        QuestionPlanItem(id="q8", category="testing", target_module=None, target_file="H.java"),
    ]
    store.save_plan("sess1", plan)

    from viva.timer import AnswerTimer

    timer = AnswerTimer(480)
    timer.start()  # nothing asked yet, t=0 -- exactly the real failure state
    pending = store.get_pending_plan_items("sess1")

    orch._select_next_item("sess1", pending, timer)

    # The old behavior marked q6/q7/q8 permanently skipped right here,
    # before even asking q1 -- with 480s (8 minutes) still on the clock
    # and only ~a few seconds actually elapsed.
    still_available = {r.question_id for r in store.get_qa_records("sess1") if r.status == "pending"}
    assert {"q6", "q7", "q8"} <= still_available


# -- FR15's third layer: embedding-based semantic duplicate detection -------


def test_cosine_similarity_identical_vectors():
    assert orchestrator_module._cosine_similarity([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) == pytest.approx(1.0)


def test_cosine_similarity_orthogonal_vectors():
    assert orchestrator_module._cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)


def test_cosine_similarity_zero_vector_returns_zero():
    assert orchestrator_module._cosine_similarity([0.0, 0.0], [1.0, 2.0]) == 0.0


def test_is_semantic_duplicate_true_above_threshold(tmp_path):
    config = _config(tmp_path, question_similarity_threshold=0.9)
    ui = FakeSessionUI(answers=[])
    orch, _store = _make_orchestrator(tmp_path, config, ui)
    orch._question_embeddings["q1"] = [1.0, 0.0]

    assert orch._is_semantic_duplicate([0.99, 0.01]) is True  # nearly identical direction


def test_is_semantic_duplicate_false_below_threshold(tmp_path):
    config = _config(tmp_path, question_similarity_threshold=0.9)
    ui = FakeSessionUI(answers=[])
    orch, _store = _make_orchestrator(tmp_path, config, ui)
    orch._question_embeddings["q1"] = [1.0, 0.0]

    assert orch._is_semantic_duplicate([0.0, 1.0]) is False  # orthogonal


def test_is_semantic_duplicate_false_with_empty_cache(tmp_path):
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    orch, _store = _make_orchestrator(tmp_path, config, ui)

    assert orch._is_semantic_duplicate([1.0, 0.0]) is False


class _ScriptedEmbeddingClient:
    """Maps specific known texts to specific vectors (for controlling
    similarity outcomes precisely); anything unlisted gets a distinct
    hash-based vector, mirroring FakeEmbeddingClient's default."""

    def __init__(self, mapping: dict[str, list[float]]) -> None:
        self._mapping = mapping

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._mapping.get(t, [float(hash(t) % 100_000)]) for t in texts]


def test_semantic_duplicate_prefers_novel_question_when_available(tmp_path, monkeypatch):
    """Regression test for a real-world finding: two real sessions against
    github.com/Dhruv0306/throttle4j each asked essentially the same
    question twice, worded differently, for plan items whose
    target_file/target_module strings didn't match exactly -- the
    string-based dedup couldn't catch it. This is the embedding-based
    layer that can.
    """
    config = _config(tmp_path, question_similarity_threshold=0.9)
    _patch_pipeline(monkeypatch)

    # q1's generated text and q2's are near-identical in embedding space
    # (same direction); q3's is orthogonal (genuinely different).
    scripted = _ScriptedEmbeddingClient({
        "Question about architecture?": [1.0, 0.0],
        "A totally different question.": [0.0, 1.0],
    })

    def fake_generate_question(plan_item, *a, **kw):
        text_by_id = {
            "q1": "Question about architecture?",
            "q2": "Question about architecture?",  # near-duplicate of q1 in embedding space
            "q3": "A totally different question.",
        }
        return GeneratedQuestion(
            plan_item=plan_item, question_text=text_by_id[plan_item.id], grounding_chunk_ids=["c1"],
        )

    monkeypatch.setattr(orchestrator_module, "generate_question", fake_generate_question)
    monkeypatch.setattr(
        orchestrator_module, "build_coverage_plan",
        lambda *a, **kw: [
            QuestionPlanItem(id="q1", category="architecture", target_module=None, target_file="A.java"),
            QuestionPlanItem(id="q2", category="testing", target_module=None, target_file="B.java"),
            QuestionPlanItem(id="q3", category="edge_case", target_module=None, target_file="C.java"),
        ],
    )

    ui = FakeSessionUI(answers=["a1", "a2", "a3"])
    store = SessionStore(str(tmp_path / "viva.db"))
    orch = Orchestrator(
        config=config, session_store=store, ui=ui,
        llm_client=object(), embedding_client=scripted, vector_store=object(),
        classification_provider=NullClassificationProvider(),
    )

    orch.start("https://github.com/owner/repo")

    # q3 (novel) should be preferred over q2 (a near-duplicate of q1) when
    # both are available -- asked before it, not instead of it. With only
    # 3 total plan items and no time pressure, q2 still eventually gets
    # asked once nothing else is left (prefer, never exclude -- same
    # discipline as the other two fixes), but its position should reflect
    # having been deprioritized.
    ask_events = [e for e in ui.events if e[0] == "ask"]
    order_by_category = [category for (_evt, _num, category) in ask_events]
    assert order_by_category == ["architecture", "edge_case", "testing"]


def test_semantic_duplicate_falls_back_when_nothing_novel_available(tmp_path, monkeypatch):
    """The other half of the same discipline as the previous two fixes:
    if every candidate tried is a near-duplicate, ask one anyway rather
    than silently skipping the round or ending the session early."""
    config = _config(tmp_path, question_similarity_threshold=0.9)
    _patch_pipeline(monkeypatch)

    def fake_generate_question(plan_item, *a, **kw):
        # Every candidate embeds identically -- there is no novel option.
        return GeneratedQuestion(
            plan_item=plan_item, question_text=f"Question about {plan_item.category}?",
            grounding_chunk_ids=["c1"],
        )

    monkeypatch.setattr(orchestrator_module, "generate_question", fake_generate_question)
    monkeypatch.setattr(
        orchestrator_module, "build_coverage_plan",
        lambda *a, **kw: [
            QuestionPlanItem(id="q1", category="architecture", target_module=None, target_file="A.java"),
            QuestionPlanItem(id="q2", category="testing", target_module=None, target_file="B.java"),
        ],
    )

    class _AllSameVectorEmbeddingClient:
        def embed(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]  # every text embeds identically

    ui = FakeSessionUI(answers=["a1", "a2"])
    store = SessionStore(str(tmp_path / "viva.db"))
    orch = Orchestrator(
        config=config, session_store=store, ui=ui,
        llm_client=object(), embedding_client=_AllSameVectorEmbeddingClient(), vector_store=object(),
        classification_provider=NullClassificationProvider(),
    )

    orch.start("https://github.com/owner/repo")

    # Both still get asked -- the duplicate check deprioritizes, never
    # excludes, so with only 2 candidates and a 3-candidate retry bound,
    # both are eventually tried and both get answered.
    session_id = store.list_sessions()[0].session_id
    records = store.get_qa_records(session_id)
    assert sum(1 for r in records if r.status == "answered") == 2


def test_seed_embedding_cache_populates_from_prior_answers(tmp_path):
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", [QuestionPlanItem(id="q1", category="architecture", target_module=None)])
    store.record_question_asked("sess1", "q1", "Why does X work this way?", ["c1"])
    store.record_answer("sess1", "q1", "because Y")

    assert "q1" not in orch._question_embeddings
    orch._seed_embedding_cache("sess1")
    assert "q1" in orch._question_embeddings


def test_generate_question_receives_prior_question_texts(tmp_path, monkeypatch):
    """FR15's primary defense (docs/system-design/
    11-phase-6-session-loop-design.md §11.12): the LLM should see what's
    already been asked this session, not just have duplicates caught
    after the fact."""
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    avoid_questions_seen = []

    def recording_generate_question(plan_item, *a, avoid_questions=None, **kw):
        avoid_questions_seen.append(list(avoid_questions or []))
        return GeneratedQuestion(
            plan_item=plan_item, question_text=f"Question about {plan_item.category}?",
            grounding_chunk_ids=["c1"],
        )

    monkeypatch.setattr(orchestrator_module, "generate_question", recording_generate_question)
    ui = FakeSessionUI(answers=["a1", "a2"])
    orch, _store = _make_orchestrator(tmp_path, config, ui)

    orch.start("https://github.com/owner/repo")

    assert len(avoid_questions_seen) == 2
    assert avoid_questions_seen[0] == []  # nothing asked yet for the first question
    assert avoid_questions_seen[1] == ["Question about architecture?"]  # q1's text, for q2


# docs/system-design/28-phase-23-validation-followups-design.md §28.3:
# replenishment used to be invisible in the log.

def test_replenish_plan_logs_when_the_plan_grows(tmp_path, monkeypatch, caplog):
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", [
        QuestionPlanItem(id="q1", category="architecture", target_module=None, architecture_topic="overview"),
    ])
    monkeypatch.setattr(
        planning_module, "build_coverage_plan",
        lambda *a, **kw: [
            QuestionPlanItem(id="q1", category="architecture", target_module=None, architecture_topic="overview"),
            QuestionPlanItem(id="q2", category="implementation_detail", target_module="core"),
            QuestionPlanItem(id="q3", category="architecture", target_module=None, architecture_topic="security"),
        ],
    )

    with caplog.at_level("INFO", logger="viva.orchestrator"):
        assert orch._replenish_plan("sess1", profile=_NO_SAMPLED_FILES_PROFILE) is True

    assert "Replenished plan for session sess1: 1 -> 3 questions" in caplog.text


def test_replenish_plan_logs_when_nothing_new_is_found(tmp_path, monkeypatch, caplog):
    config = _config(tmp_path)
    ui = FakeSessionUI(answers=[])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    existing_plan = [
        QuestionPlanItem(id="q1", category="architecture", target_module=None, architecture_topic="overview"),
    ]
    store.save_plan("sess1", existing_plan)
    monkeypatch.setattr(planning_module, "build_coverage_plan", lambda *a, **kw: existing_plan)

    with caplog.at_level("INFO", logger="viva.orchestrator"):
        assert orch._replenish_plan("sess1", profile=_NO_SAMPLED_FILES_PROFILE) is False

    assert (
        "Plan replenishment found no new coverage for session sess1 "
        "(1 question(s) already planned)"
    ) in caplog.text


def test_replenish_plan_stops_when_only_near_duplicates_of_asked_questions_remain(tmp_path, monkeypatch):
    """Phase 26 (docs/system-design/31-phase-26-followups-design.md §31.2):
    on a very small repo the rebuilt plan's new tail is just the same
    architecture topic again. Persisting it would ask the candidate the
    same thing twice, so replenishment must report nothing new and let the
    session end as QUESTIONS_EXHAUSTED."""
    config = _config(tmp_path)
    orch, store = _make_orchestrator(tmp_path, config, FakeSessionUI(answers=[]))
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", [
        QuestionPlanItem(id="q1", category="architecture", target_module=None, architecture_topic="overview"),
    ])
    store.record_question_asked("sess1", "q1", "How is this laid out?", [])
    store.record_answer("sess1", "q1", "like so")
    monkeypatch.setattr(
        planning_module, "build_coverage_plan",
        lambda profile, cfg: [
            QuestionPlanItem(id="q1", category="architecture", target_module=None, architecture_topic="overview"),
            QuestionPlanItem(id="q2", category="architecture", target_module=None, architecture_topic="overview"),
        ][: cfg.max_questions],
    )

    assert orch._replenish_plan("sess1", profile=_NO_SAMPLED_FILES_PROFILE) is False
    assert {r.question_id for r in store.get_qa_records("sess1")} == {"q1"}


def test_start_forwards_analyzer_progress_to_the_ui(tmp_path, monkeypatch):
    """Phase 26 (docs/system-design/31-phase-26-followups-design.md §31.4):
    the orchestrator hands the analyzer a callback that reaches
    `ui.stage_progress` under the "Analyzing codebase" stage name."""
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)

    def analyze_with_progress(ingest_result, cfg, llm, on_progress=None):
        assert on_progress is not None
        on_progress("summarizing files", 1, 2)
        on_progress("summarizing files", 2, 2)
        return _fake_analysis_result()

    monkeypatch.setattr(orchestrator_module, "analyze_repo", analyze_with_progress)
    ui = FakeSessionUI(answers=["answer one", "answer two"])
    orch, _store = _make_orchestrator(tmp_path, config, ui)

    orch.start("https://github.com/owner/repo", branch="main")

    progress = [e for e in ui.events if e[0] == "stage_progress"]
    assert progress == [
        ("stage_progress", "Analyzing codebase", "summarizing files", 1, 2),
        ("stage_progress", "Analyzing codebase", "summarizing files", 2, 2),
    ]


# -- Phase 27: duplicate questions (docs/system-design/32-phase-27-duplicate-
# questions-design.md §32.2, §32.3) ---------------------------------------------

_RETURN_VALUE_Q = "How does the `main` function use the return value from `sum1ToN(i)` to format the output string?"
_RETURN_VALUE_REPHRASED = "How does the `main` function utilize the return value from `sum1ToN(i)` to format the output string?"


class _DistinctEmbeddingClient:
    """Every distinct text gets its own one-hot vector, so any two
    different texts have cosine similarity 0 and the embedding layer never
    calls anything a duplicate: only the word-overlap layer can."""

    def __init__(self) -> None:
        self._index: dict[str, int] = {}

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = []
        for text in texts:
            position = self._index.setdefault(text, len(self._index))
            vectors.append([1.0 if i == position else 0.0 for i in range(64)])
        return vectors


class _RecordingUI(FakeSessionUI):
    """FakeSessionUI that also remembers the text of each question shown,
    in order. The order must not be read back from `asked_at`: Windows'
    clock ticks about every 15 ms, so consecutive questions can share a
    timestamp and sort in storage order instead (this made a test pass on
    Linux and fail on the author's Windows machine)."""

    def __init__(self, answers):
        super().__init__(answers=answers)
        self.asked_texts: list[str] = []

    def ask_question(self, question_text, category, question_number):
        self.asked_texts.append(question_text)
        super().ask_question(question_text, category, question_number)


def _run_scripted_session(
    tmp_path, monkeypatch, texts_by_id: dict[str, str], answers: int,
    embedding_client=None, llm_client=None,
):
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    plan = [
        QuestionPlanItem(id=qid, category="architecture", target_module=None, target_file=f"F{n}.java")
        for n, qid in enumerate(texts_by_id)
    ]
    monkeypatch.setattr(orchestrator_module, "build_coverage_plan", lambda *a, **kw: list(plan))
    generated_ids: list[str] = []

    def _generate(plan_item, *a, **kw):
        generated_ids.append(plan_item.id)  # one entry per model call to write a question
        return GeneratedQuestion(
            plan_item=plan_item, question_text=texts_by_id[plan_item.id], grounding_chunk_ids=["c1"]
        )

    monkeypatch.setattr(orchestrator_module, "generate_question", _generate)
    ui = _RecordingUI(answers=[f"a{n}" for n in range(answers)])
    ui.generated_ids = generated_ids
    store = SessionStore(str(tmp_path / "viva.db"))
    orch = Orchestrator(
        config=config, session_store=store, ui=ui,
        llm_client=llm_client if llm_client is not None else object(),
        embedding_client=embedding_client if embedding_client is not None else _DistinctEmbeddingClient(),
        vector_store=object(),
        classification_provider=NullClassificationProvider(),
    )
    session_id = orch.start("https://github.com/owner/repo")
    return store, session_id, ui


def test_a_round_of_only_duplicates_is_skipped_once_enough_has_been_asked(tmp_path, monkeypatch):
    store, session_id, _ui = _run_scripted_session(
        tmp_path, monkeypatch,
        {
            "q1": "What is the purpose of the retry loop in the HTTP client?",
            "q2": "Which database holds the persisted sessions and why?",
            "q3": "Why is the configuration loaded from environment variables?",
            "q4": _RETURN_VALUE_Q,
            "q5": _RETURN_VALUE_REPHRASED,
            "q6": "How does the `main` function use the return value from `sum1ToN(i)` to format the output string?",
        },
        answers=4,
    )
    records = {r.question_id: r for r in store.get_qa_records(session_id)}

    assert records["q4"].status == "answered"
    assert records["q5"].status == "skipped_duplicate_question"
    assert records["q6"].status == "skipped_duplicate_question"
    assert sum(1 for r in records.values() if r.status == "answered") == 4
    # The session ends instead of asking the two rephrases (the stored
    # status is overwritten with COMPLETE at the end, so the skipped
    # records above are what shows it did not just run out of answers).
    assert store.get_session(session_id).status == "COMPLETE"


def test_duplicates_are_still_asked_while_fewer_than_three_questions_have_been_asked(tmp_path, monkeypatch):
    """The floor (§32.3): an over-eager similarity must never leave a
    session with a couple of questions."""
    store, session_id, _ui = _run_scripted_session(
        tmp_path, monkeypatch,
        {"q1": _RETURN_VALUE_Q, "q2": _RETURN_VALUE_REPHRASED},
        answers=2,
    )
    records = {r.question_id: r for r in store.get_qa_records(session_id)}

    assert records["q1"].status == "answered"
    assert records["q2"].status == "answered"


def test_word_overlap_prefers_a_novel_question_over_a_rephrase(tmp_path, monkeypatch):
    """With the embedding layer unable to see any duplicate, the order
    shows the word-overlap layer working: the rephrase is deferred behind
    a genuinely different question."""
    store, session_id, ui = _run_scripted_session(
        tmp_path, monkeypatch,
        {
            "q1": _RETURN_VALUE_Q,
            "q2": _RETURN_VALUE_REPHRASED,
            "q3": "Why does the loop stop at eleven and not ten?",
        },
        answers=3,
    )
    ids_by_text = {
        _RETURN_VALUE_Q: "q1",
        _RETURN_VALUE_REPHRASED: "q2",
        "Why does the loop stop at eleven and not ten?": "q3",
    }

    assert [ids_by_text[t] for t in ui.asked_texts] == ["q1", "q3", "q2"]


def test_skipped_duplicate_questions_count_as_skipped_in_the_summary(tmp_path, monkeypatch):
    store, session_id, ui = _run_scripted_session(
        tmp_path, monkeypatch,
        {
            "q1": "What is the purpose of the retry loop in the HTTP client?",
            "q2": "Which database holds the persisted sessions and why?",
            "q3": "Why is the configuration loaded from environment variables?",
            "q4": _RETURN_VALUE_Q,
            "q5": _RETURN_VALUE_REPHRASED,
        },
        answers=4,
    )

    assert ui.summary.questions_skipped == 1


# -- Phase 28: the paraphrase judge (docs/system-design/33-phase-28-log-and-
# report-fixes-design.md §33.4) ------------------------------------------------

_Q1 = "What is the purpose of the retry loop in the HTTP client?"
_Q2 = "Which database holds the persisted sessions and why?"
_Q3 = "Why is the configuration loaded from environment variables?"
_REPHRASE = "What role does the HTTP client's retry loop play?"  # same fact as _Q1, other words


class _VectorTable:
    """Embedding client that returns a fixed vector per question text, so the
    cosine similarity between two questions is exactly what a test says."""

    def __init__(self, vectors: dict[str, list[float]]) -> None:
        self._vectors = vectors

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vectors[t] for t in texts]


def _similar_to_first(cosine: float) -> list[float]:
    """A unit vector whose cosine similarity to e1 is `cosine`."""
    return [cosine, 0.0, 0.0, (1 - cosine**2) ** 0.5]


def _table(candidate_vector: list[float]) -> _VectorTable:
    return _VectorTable(
        {
            _Q1: [1.0, 0.0, 0.0, 0.0],
            _Q2: [0.0, 1.0, 0.0, 0.0],
            _Q3: [0.0, 0.0, 1.0, 0.0],
            _REPHRASE: candidate_vector,
        }
    )


class _Judge:
    def __init__(self, verdict=True, raises=False) -> None:
        self.verdict, self.raises, self.calls = verdict, raises, []

    def same_question(self, question_a, question_b):
        self.calls.append((question_a, question_b))
        if self.raises:
            raise RuntimeError("model unavailable")
        return self.verdict


def _run_with_judge(tmp_path, monkeypatch, cosine, judge):
    store, session_id, ui = _run_scripted_session(
        tmp_path, monkeypatch,
        {"q1": _Q1, "q2": _Q2, "q3": _Q3, "q4": _REPHRASE},
        answers=4,
        embedding_client=_table(_similar_to_first(cosine)),
        llm_client=judge,
    )
    return {r.question_id: r.status for r in store.get_qa_records(session_id)}, ui


def test_a_borderline_candidate_the_judge_calls_the_same_fact_is_skipped(tmp_path, monkeypatch):
    judge = _Judge(verdict=True)

    statuses, _ui = _run_with_judge(tmp_path, monkeypatch, 0.85, judge)

    assert statuses["q4"] == "skipped_duplicate_question"
    assert judge.calls == [(_Q1, _REPHRASE)]  # asked about the nearest earlier question


def test_a_borderline_candidate_the_judge_calls_different_is_asked(tmp_path, monkeypatch):
    judge = _Judge(verdict=False)

    statuses, _ui = _run_with_judge(tmp_path, monkeypatch, 0.85, judge)

    assert statuses["q4"] == "answered"
    assert len(judge.calls) == 1


def test_the_judge_is_not_called_below_the_band(tmp_path, monkeypatch):
    judge = _Judge(verdict=True)

    statuses, _ui = _run_with_judge(tmp_path, monkeypatch, 0.5, judge)

    assert statuses["q4"] == "answered"
    assert judge.calls == []


def test_the_judge_is_not_called_just_under_the_floor_but_is_just_over_it(tmp_path, monkeypatch):
    # Not exactly 0.80: a cosine computed from floats should not decide a test.
    just_under, just_over = _Judge(), _Judge()

    _run_with_judge(tmp_path / "a", monkeypatch, 0.79, just_under)
    _run_with_judge(tmp_path / "b", monkeypatch, 0.81, just_over)

    assert just_under.calls == []
    assert len(just_over.calls) == 1


def test_at_or_above_the_threshold_the_embedding_check_decides_without_the_judge(tmp_path, monkeypatch):
    judge = _Judge(verdict=False)

    statuses, _ui = _run_with_judge(tmp_path, monkeypatch, 0.92, judge)

    assert statuses["q4"] == "skipped_duplicate_question"
    assert judge.calls == []


@pytest.mark.parametrize("judge", [_Judge(raises=True), _Judge(verdict=None)])
def test_a_judge_that_fails_or_has_no_opinion_never_shortens_the_session(tmp_path, monkeypatch, judge):
    statuses, _ui = _run_with_judge(tmp_path, monkeypatch, 0.85, judge)

    assert statuses["q4"] == "answered"


def test_a_client_without_a_judge_behaves_as_before(tmp_path, monkeypatch):
    """`object()` has no same_question at all, as in every older test double."""
    store, session_id, _ui = _run_scripted_session(
        tmp_path, monkeypatch, {"q1": _Q1, "q2": _Q2, "q3": _Q3, "q4": _REPHRASE}, answers=4,
        embedding_client=_table(_similar_to_first(0.85)), llm_client=object(),
    )

    assert {r.question_id: r.status for r in store.get_qa_records(session_id)}["q4"] == "answered"


# -- Phase 29: skipped text (docs/system-design/34-phase-29-skipped-text-and-
# non-answer-report-design.md §34.2) ----------------------------------------------

def test_skipped_duplicates_keep_their_generated_text_and_it_is_never_treated_as_asked(tmp_path, monkeypatch):
    store, session_id, _ui = _run_scripted_session(
        tmp_path, monkeypatch,
        {
            "q1": "What is the purpose of the retry loop in the HTTP client?",
            "q2": "Which database holds the persisted sessions and why?",
            "q3": "Why is the configuration loaded from environment variables?",
            "q4": _RETURN_VALUE_Q,
            "q5": _RETURN_VALUE_REPHRASED,
        },
        answers=4,
    )
    records = {r.question_id: r for r in store.get_qa_records(session_id)}

    assert records["q5"].status == "skipped_duplicate_question"
    assert records["q5"].question_text == _RETURN_VALUE_REPHRASED
    assert records["q5"].asked_at is None


def test_a_skipped_text_is_not_in_the_avoid_list_or_the_resume_embedding_cache(tmp_path, monkeypatch):
    store, session_id, _ui = _run_scripted_session(
        tmp_path, monkeypatch,
        {
            "q1": "What is the purpose of the retry loop in the HTTP client?",
            "q2": "Which database holds the persisted sessions and why?",
            "q3": "Why is the configuration loaded from environment variables?",
            "q4": _RETURN_VALUE_Q,
            "q5": _RETURN_VALUE_REPHRASED,
        },
        answers=4,
    )
    orch = Orchestrator(
        config=_config(tmp_path), session_store=store, ui=FakeSessionUI(answers=[]), llm_client=object(),
        embedding_client=_DistinctEmbeddingClient(), vector_store=object(),
        classification_provider=NullClassificationProvider(),
    )

    assert _RETURN_VALUE_REPHRASED not in orch._already_asked_question_texts(session_id)
    assert _RETURN_VALUE_Q in orch._already_asked_question_texts(session_id)
    orch._seed_embedding_cache(session_id)
    assert "q5" not in orch._question_embeddings
    assert "q4" in orch._question_embeddings


# -- Phase 30: duplicate logging and per-session files (docs/system-design/
# 35-phase-30-session-logs-and-duplicate-logging-design.md §35.3) ---------------

def _duplicates_log(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "viva.duplicates"]


def test_a_word_overlap_rejection_is_logged_with_the_reason_and_both_questions(tmp_path, monkeypatch, caplog):
    with caplog.at_level("INFO", logger="viva.duplicates"):
        _run_scripted_session(
            tmp_path, monkeypatch,
            {"q1": _RETURN_VALUE_Q, "q2": _RETURN_VALUE_REPHRASED, "q3": "Why does the loop stop at eleven and not ten?"},
            answers=3,
        )

    messages = _duplicates_log(caplog)
    rejected = [m for m in messages if m.startswith("Rejected duplicate")]
    # The rephrase is rejected each round it is generated (behind a novel
    # question first, then once more when it is all that is left).
    assert rejected and all("(word overlap)" in m for m in rejected)
    assert "utilize the return value" in rejected[0] and "use the return value" in rejected[0]
    # Fewer than 3 questions were asked, so it is asked anyway, and the log says so.
    assert any(m.startswith("Asking a duplicate anyway") and "utilize the return value" in m for m in messages)


def test_an_embedding_rejection_is_logged_with_the_similarity_and_the_matched_question_id(tmp_path, monkeypatch, caplog):
    judge = _Judge(verdict=False)
    with caplog.at_level("INFO", logger="viva.duplicates"):
        _run_with_judge(tmp_path, monkeypatch, 0.92, judge)

    rejected = [m for m in _duplicates_log(caplog) if m.startswith("Rejected duplicate")]
    assert len(rejected) == 1
    assert "embedding similarity 0.920 to q1" in rejected[0]


def test_a_judge_that_says_same_fact_is_logged_twice_the_call_and_the_rejection(tmp_path, monkeypatch, caplog):
    with caplog.at_level("INFO", logger="viva.duplicates"):
        _run_with_judge(tmp_path, monkeypatch, 0.85, _Judge(verdict=True))

    messages = _duplicates_log(caplog)
    judged = [m for m in messages if m.startswith("Paraphrase judge")]
    rejected = [m for m in messages if m.startswith("Rejected duplicate")]
    assert len(judged) == 1 and "similarity 0.850 to q1 -> same fact" in judged[0]
    assert len(rejected) == 1 and "model judge, similarity 0.850 to q1" in rejected[0]


def test_a_judge_that_says_different_is_logged_and_nothing_is_rejected(tmp_path, monkeypatch, caplog):
    with caplog.at_level("INFO", logger="viva.duplicates"):
        _run_with_judge(tmp_path, monkeypatch, 0.85, _Judge(verdict=False))

    messages = _duplicates_log(caplog)
    assert any("-> different fact" in m for m in messages)
    assert not any(m.startswith("Rejected duplicate") for m in messages)


@pytest.mark.parametrize("judge, wording", [(_Judge(raises=True), "no opinion"), (_Judge(verdict=None), "no opinion")])
def test_a_judge_failure_is_logged_as_no_opinion(tmp_path, monkeypatch, caplog, judge, wording):
    with caplog.at_level("INFO", logger="viva.duplicates"):
        _run_with_judge(tmp_path, monkeypatch, 0.85, judge)

    assert any(wording in m for m in _duplicates_log(caplog))


def test_the_judge_is_not_logged_when_it_was_never_called(tmp_path, monkeypatch, caplog):
    with caplog.at_level("INFO", logger="viva.duplicates"):
        _run_with_judge(tmp_path, monkeypatch, 0.5, _Judge(verdict=True))

    assert _duplicates_log(caplog) == []


def test_a_long_question_is_cut_in_the_log_line(tmp_path, monkeypatch, caplog):
    from viva.orchestrator import _brief

    assert _brief("a   b\n c") == "a b c"
    assert _brief("x" * 500).endswith("...") and len(_brief("x" * 500)) == 160


def test_a_session_started_through_the_orchestrator_writes_its_own_log_file(tmp_path, monkeypatch, caplog):
    import datetime as dt

    import viva.session_logging as session_logging

    logs = tmp_path / "logs"
    router = session_logging.install_session_logging(
        logs, logging.Formatter("%(levelname)s %(name)s: %(message)s"), (logging.getLogger("viva"),),
    )
    logging.getLogger("viva").setLevel(logging.INFO)
    try:
        store, session_id, _ui = _run_scripted_session(
            tmp_path, monkeypatch,
            {"q1": _RETURN_VALUE_Q, "q2": _RETURN_VALUE_REPHRASED, "q3": "Why does the loop stop at eleven and not ten?"},
            answers=3,
        )
    finally:
        logging.getLogger("viva").removeHandler(router)
        router.close()
        session_logging._router = None

    path = logs / f"log_{dt.date.today():%Y_%m_%d}_session_{session_id}.log"
    text = path.read_text(encoding="utf-8")
    assert "viva.duplicates: Rejected duplicate" in text
    assert session_id in text


# -- Phase 31: early skip and resume log (docs/system-design/36-phase-31-resume-
# log-and-early-skip-design.md §36.2, §36.3) -----------------------------------

_NOVEL_A = "What is the purpose of the retry loop in the HTTP client?"
_NOVEL_B = "Which database holds the persisted sessions and why?"
_NOVEL_C = "Why is the configuration loaded from environment variables?"
_NOVEL_D = "How are errors from the clone step reported to the user?"


def test_once_three_are_asked_a_duplicate_is_skipped_the_round_it_is_rejected(tmp_path, monkeypatch):
    """Before this, a duplicate that lost to a novel candidate stayed pending
    and was regenerated every round, almost always with the same text."""
    store, session_id, ui = _run_scripted_session(
        tmp_path, monkeypatch,
        {"q1": _NOVEL_A, "q2": _NOVEL_B, "q3": _NOVEL_C, "q4": _NOVEL_A, "q5": _NOVEL_D},
        answers=4,
    )
    records = {r.question_id: r for r in store.get_qa_records(session_id)}

    assert records["q4"].status == "skipped_duplicate_question"
    assert records["q4"].question_text == _NOVEL_A  # what was skipped is kept
    assert records["q5"].status == "answered"
    assert ui.generated_ids.count("q4") == 1  # not regenerated in later rounds


def test_below_three_asked_a_rejected_duplicate_is_still_retried_later(tmp_path, monkeypatch):
    """The floor (Phase 27 §32.3) is unchanged: a session must never be left
    with a couple of questions because a duplicate was dropped early."""
    store, session_id, ui = _run_scripted_session(
        tmp_path, monkeypatch,
        {"q1": _NOVEL_A, "q2": _NOVEL_A, "q3": _NOVEL_B},
        answers=3,
    )
    records = {r.question_id: r for r in store.get_qa_records(session_id)}

    assert records["q2"].status == "answered"  # asked anyway once nothing else was left
    assert ui.generated_ids.count("q2") == 2   # rejected behind q3, then regenerated


def test_a_judge_flagged_duplicate_is_skipped_early_too(tmp_path, monkeypatch):
    table = _VectorTable(
        {
            _Q1: [1.0, 0.0, 0.0, 0.0, 0.0],
            _Q2: [0.0, 1.0, 0.0, 0.0, 0.0],
            _Q3: [0.0, 0.0, 1.0, 0.0, 0.0],
            _REPHRASE: [0.85, 0.0, 0.0, (1 - 0.85**2) ** 0.5, 0.0],
            _NOVEL_D: [0.0, 0.0, 0.0, 0.0, 1.0],
        }
    )
    judge = _Judge(verdict=True)

    store, session_id, ui = _run_scripted_session(
        tmp_path, monkeypatch,
        {"q1": _Q1, "q2": _Q2, "q3": _Q3, "q4": _REPHRASE, "q5": _NOVEL_D},
        answers=4, embedding_client=table, llm_client=judge,
    )
    records = {r.question_id: r.status for r in store.get_qa_records(session_id)}

    assert records["q4"] == "skipped_duplicate_question"
    assert records["q5"] == "answered"
    assert ui.generated_ids.count("q4") == 1
    assert len(judge.calls) == 1  # judged once, not once per round


def test_early_skip_is_logged_with_the_count(tmp_path, monkeypatch, caplog):
    with caplog.at_level("INFO", logger="viva.orchestrator"):
        _run_scripted_session(
            tmp_path, monkeypatch,
            {"q1": _NOVEL_A, "q2": _NOVEL_B, "q3": _NOVEL_C, "q4": _NOVEL_A, "q5": _NOVEL_D},
            answers=4,
        )

    assert any("Skipped 1 candidate question(s)" in r.getMessage() for r in caplog.records)


def test_resume_logs_where_the_session_picks_up(tmp_path, monkeypatch, caplog):
    from viva.profile import ProjectProfile

    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    ui = FakeSessionUI(answers=["a1", "a2"])
    orch, store = _make_orchestrator(tmp_path, config, ui)
    profile = ProjectProfile.build(_fake_ingest_result(), _fake_analysis_result())
    profile_path = tmp_path / "sess1-profile.json"
    profile.save(profile_path)
    store.create_session("sess1", "https://github.com/owner/repo", "main", None, 1800)
    store.set_pipeline_artifacts(
        "sess1", repo_slug="owner/repo", commit_sha="abc123",
        collection_name="owner--repo-abc123", profile_path=str(profile_path),
    )
    store.save_plan("sess1", [
        QuestionPlanItem(id="q1", category="architecture", target_module=None),
        QuestionPlanItem(id="q2", category="architecture", target_module=None),
    ])
    store.update_status("sess1", "IN_PROGRESS")
    monkeypatch.setattr(orch, "_replenish_plan", lambda *a, **kw: False)

    with caplog.at_level("INFO", logger="viva.orchestrator"):
        orch.resume("sess1")

    resumed = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Resuming session")]
    assert len(resumed) == 1
    assert "Resuming session sess1 from status IN_PROGRESS: 0 question(s) answered, 2 pending" in resumed[0]
    assert "0 of 1800 answer-seconds used" in resumed[0]


def test_resume_log_mentions_a_requeued_unanswered_question(tmp_path, monkeypatch, caplog):
    from viva.profile import ProjectProfile

    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    orch, store = _make_orchestrator(tmp_path, config, FakeSessionUI(answers=["a1"]))
    profile = ProjectProfile.build(_fake_ingest_result(), _fake_analysis_result())
    profile_path = tmp_path / "sess1-profile.json"
    profile.save(profile_path)
    store.create_session("sess1", "https://github.com/owner/repo", "main", None, 1800)
    store.set_pipeline_artifacts(
        "sess1", repo_slug="owner/repo", commit_sha="abc123",
        collection_name="owner--repo-abc123", profile_path=str(profile_path),
    )
    store.save_plan("sess1", [QuestionPlanItem(id="q1", category="architecture", target_module=None)])
    store.record_question_asked("sess1", "q1", "Interrupted question?", [])  # on screen when the process died
    store.update_status("sess1", "IN_PROGRESS")
    monkeypatch.setattr(orch, "_replenish_plan", lambda *a, **kw: False)

    with caplog.at_level("INFO", logger="viva.orchestrator"):
        orch.resume("sess1")

    resumed = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("Resuming session"))
    assert "1 unanswered question(s) requeued" in resumed


def test_analysis_stage_detail_mentions_a_grammar_fallback(tmp_path, monkeypatch):
    # Phase 32: the Analysis stage line, which both the CLI and the web UI
    # show, says when a grammar download failure changed how files were read.
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    result = _fake_analysis_result()
    result.analysis_stats.grammar_unavailable_by_language["java"] = 14
    monkeypatch.setattr(orchestrator_module, "analyze_repo", lambda *a, **kw: result)
    ui = FakeSessionUI(answers=["answer one", "answer two"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    orch.start("https://github.com/owner/repo")

    detail = [e for e in ui.events if e[0] == "stage_completed" and e[1] == "Analysis"][0][2]
    assert detail.startswith("1 module(s) summarized")
    assert "14 file(s) used line-window extraction" in detail
    assert "java" in detail


def test_analysis_stage_detail_is_unchanged_without_a_grammar_fallback(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _patch_pipeline(monkeypatch)
    ui = FakeSessionUI(answers=["answer one", "answer two"])
    orch, store = _make_orchestrator(tmp_path, config, ui)

    orch.start("https://github.com/owner/repo")

    detail = [e for e in ui.events if e[0] == "stage_completed" and e[1] == "Analysis"][0][2]
    assert detail == "1 module(s) summarized"
