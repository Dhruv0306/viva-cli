"""Tests for the FastAPI app (docs/plan.md Phase 10, docs/system-design/
15-phase-10-web-ui-design.md \u00a715.5).

Live-session routes (start/resume/state/answer) mock `SessionRegistry`
itself, the same "mock the thing this layer delegates to" pattern
`test_cli_session.py` uses for `Orchestrator` -- `SessionRegistry`'s own
thread-bridging behavior is covered by `test_web_registry.py`. list/
report/cleanup exercise a real `SessionStore`/`VectorStore` against a
tmp DB, following `test_cli_report.py`/`test_cli_cleanup.py`'s pattern,
since those routes' whole job is reading and formatting what's actually
persisted -- there's nothing worth mocking there either.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest

from fastapi.testclient import TestClient

from viva.config import Config
from viva.ingest.clone import CloneError
from viva.orchestrator import (
    InvalidParametersError,
    SessionAlreadyCompleteError,
    SessionNotFoundError,
    SessionNotResumableError,
)
from viva.questiongen.models import QuestionPlanItem
from viva.schemas import EvaluationRecord
from viva.storage import SessionStore
from viva.web.app import create_app, _requires_auth
from viva.web.registry import TooManyActiveSessionsError


def _config(tmp_path):
    return Config(
        llm_model="gemma4:e4b", embedding_model="nomic-embed-text", temperature=0.3,
        ollama_host="http://localhost:11434", viva_duration_minutes=30, max_questions=20, max_questions_explicit=True,
        max_followup_depth=2, session_retention_days=30, max_files=200,
        test_file_quota_pct=30, github_token=None, map_reduce_batch_size=10,
        max_reduce_context_tokens=None, line_window_size=60, line_window_overlap=10,
        vector_db_path=str(tmp_path / "chroma"), top_k_retrieval=8, max_retrieval_distance=None,
        session_db_path=str(tmp_path / "viva.db"), avg_time_per_category_seconds=90,
        question_similarity_threshold=0.85, eval_flush_timeout_seconds=5.0,
        report_max_items_per_section=10,
        voice_enabled=False, stt_model_size="base", tts_voice="en_US-lessac-medium",
        voice_cache_dir="./data/voice_models", voice_max_answer_seconds=120,
        voice_silence_timeout_seconds=2.5,
        max_concurrent_sessions=5,
    )


class _FakeUI:
    def __init__(self, stage="awaiting_answer"):
        self.stage = stage
        self.answers: list[str] = []
        self.timer = "fake-timer-sentinel"  # Phase 12: just needs to be passed through

    def snapshot(self) -> dict:
        return {
            "session_id": "sess-fixed-id", "stage": self.stage, "detail": None,
            "question_text": "Why is this a dataclass?", "category": "design",
            "question_number": 1, "error_message": None, "summary": None,
            "remaining_seconds": 120.0,
        }

    def submit_answer(self, text: str) -> bool:
        if self.stage != "awaiting_answer":
            return False
        self.answers.append(text)
        return True


class _FakeRegistry:
    """Stand-in for `SessionRegistry`, swapped in via `mocker.patch`."""

    def __init__(self, config):
        self.config = config
        self.sessions: dict[str, _FakeUI] = {}
        self.start_exc = None
        self.resume_exc = None
        self.shutdown_called = False
        self.voice_available_result = (True, None)
        self.synthesize_exc = None
        self.synthesize_return = b"FAKE-WAV-BYTES"
        self.synthesize_calls: list[str] = []
        self.transcribe_exc = None
        self.transcribe_return = "a transcribed answer"
        self.transcribe_calls: list[tuple] = []

    def start_session(self, repo_url, branch, duration_minutes, session_name):
        if self.start_exc:
            raise self.start_exc
        ui = _FakeUI()
        self.sessions["sess-fixed-id"] = ui
        return "sess-fixed-id"

    def resume_session(self, session_id):
        if self.resume_exc:
            raise self.resume_exc
        ui = _FakeUI()
        self.sessions[session_id] = ui
        return ui

    def get(self, session_id):
        return self.sessions.get(session_id)

    def shutdown(self):
        self.shutdown_called = True

    def voice_available(self):
        return self.voice_available_result

    def synthesize(self, text):
        self.synthesize_calls.append(text)
        if self.synthesize_exc:
            raise self.synthesize_exc
        return self.synthesize_return

    def transcribe(self, pcm, timer):
        self.transcribe_calls.append((pcm, timer))
        if self.transcribe_exc:
            raise self.transcribe_exc
        return self.transcribe_return


def _client_with_fake_registry(mocker, tmp_path) -> tuple[TestClient, _FakeRegistry]:
    fake = _FakeRegistry(_config(tmp_path))
    mocker.patch("viva.web.app.SessionRegistry", return_value=fake)
    app = create_app(_config(tmp_path))
    return TestClient(app), fake


# -- POST /api/sessions ------------------------------------------------------

def test_start_session_returns_session_id(mocker, tmp_path):
    client, _fake = _client_with_fake_registry(mocker, tmp_path)

    response = client.post("/api/sessions", json={"repo_url": "https://github.com/owner/repo"})

    assert response.status_code == 200
    assert response.json() == {"session_id": "sess-fixed-id"}


def test_start_session_failure_returns_500(mocker, tmp_path):
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.start_exc = RuntimeError("SessionStore is unavailable")

    response = client.post("/api/sessions", json={"repo_url": "https://github.com/owner/repo"})

    assert response.status_code == 500


def test_start_session_clone_error_returns_400(mocker, tmp_path):
    # docs/system-design/19-panel-review-findings-2026-09.md §19.5.2 --
    # a malformed repo_url is bad input, not an unexpected server error.
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.start_exc = CloneError("Could not derive a github.com owner/repo slug from ...")

    response = client.post("/api/sessions", json={"repo_url": "not-a-real-url"})

    assert response.status_code == 400


def test_start_session_invalid_parameters_error_returns_400(mocker, tmp_path):
    # docs/system-design/19-panel-review-findings-2026-09.md §19.3.1 --
    # a non-positive duration_minutes is also bad input, not a 500 and
    # not the 422 a Pydantic Field constraint would have produced.
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.start_exc = InvalidParametersError("duration_minutes must be positive, got 0.")

    response = client.post(
        "/api/sessions", json={"repo_url": "https://github.com/owner/repo", "duration_minutes": 0},
    )

    assert response.status_code == 400


def test_start_session_too_many_active_returns_429(mocker, tmp_path):
    # design doc docs/system-design/
    # 25-phase-20-serve-hardening-onboarding-design.md §25.2 -- the
    # SessionRegistry-level check is covered by test_web_registry.py;
    # this covers app.py's own mapping of that exception to the HTTP
    # layer, same as every other exception -> status-code mapping in
    # this file.
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.start_exc = TooManyActiveSessionsError(
        "5 session(s) already active on this server."
    )

    response = client.post("/api/sessions", json={"repo_url": "https://github.com/owner/repo"})

    assert response.status_code == 429


# -- POST /api/sessions/{id}/resume ------------------------------------------

def test_resume_not_found_returns_404(mocker, tmp_path):
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.resume_exc = SessionNotFoundError("No session found with id 'x'.")

    response = client.post("/api/sessions/x/resume")

    assert response.status_code == 404


def test_resume_already_complete_returns_409(mocker, tmp_path):
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.resume_exc = SessionAlreadyCompleteError("Session x is already complete.")

    response = client.post("/api/sessions/x/resume")

    assert response.status_code == 409


def test_resume_not_resumable_returns_409(mocker, tmp_path):
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.resume_exc = SessionNotResumableError("Session x was interrupted during setup.")

    response = client.post("/api/sessions/x/resume")

    assert response.status_code == 409


def test_resume_too_many_active_returns_429(mocker, tmp_path):
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.resume_exc = TooManyActiveSessionsError(
        "5 session(s) already active on this server."
    )

    response = client.post("/api/sessions/x/resume")

    assert response.status_code == 429


def test_resume_success_returns_session_id(mocker, tmp_path):
    client, _fake = _client_with_fake_registry(mocker, tmp_path)

    response = client.post("/api/sessions/sess-fixed-id/resume")

    assert response.status_code == 200
    assert response.json() == {"session_id": "sess-fixed-id"}


# -- GET /api/sessions/{id}/state --------------------------------------------

def test_state_unknown_session_returns_404(mocker, tmp_path):
    client, _fake = _client_with_fake_registry(mocker, tmp_path)

    response = client.get("/api/sessions/never-started/state")

    assert response.status_code == 404


def test_state_returns_snapshot(mocker, tmp_path):
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.sessions["sess-fixed-id"] = _FakeUI()

    response = client.get("/api/sessions/sess-fixed-id/state")

    assert response.status_code == 200
    body = response.json()
    assert body["stage"] == "awaiting_answer"
    assert body["question_text"] == "Why is this a dataclass?"


# -- POST /api/sessions/{id}/answer ------------------------------------------

def test_submit_answer_unknown_session_returns_404(mocker, tmp_path):
    client, _fake = _client_with_fake_registry(mocker, tmp_path)

    response = client.post("/api/sessions/never-started/answer", json={"text": "hi"})

    assert response.status_code == 404


def test_submit_answer_success(mocker, tmp_path):
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    ui = _FakeUI()
    fake.sessions["sess-fixed-id"] = ui

    response = client.post("/api/sessions/sess-fixed-id/answer", json={"text": "my answer"})

    assert response.status_code == 200
    assert ui.answers == ["my answer"]


def test_submit_answer_when_not_awaiting_returns_409(mocker, tmp_path):
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.sessions["sess-fixed-id"] = _FakeUI(stage="working")

    response = client.post("/api/sessions/sess-fixed-id/answer", json={"text": "too late"})

    assert response.status_code == 409


# -- Voice (Phase 12, docs/system-design/17-phase-12-web-voice-io-design.md) -

# -- GET /api/voice/available --------------------------------------------

def test_voice_available_reports_true(mocker, tmp_path):
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.voice_available_result = (True, None)

    response = client.get("/api/voice/available")

    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert body["reason"] is None
    assert body["max_answer_seconds"] == 120
    assert body["silence_timeout_seconds"] == 2.5


def test_voice_available_reports_false_with_reason(mocker, tmp_path):
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.voice_available_result = (False, "Voice mode is disabled on this server.")

    response = client.get("/api/voice/available")

    assert response.status_code == 200
    body = response.json()
    assert body["available"] is False
    assert body["reason"] == "Voice mode is disabled on this server."


# -- GET /api/sessions/{id}/question-audio --------------------------------

def test_question_audio_unknown_session_returns_404(mocker, tmp_path):
    client, _fake = _client_with_fake_registry(mocker, tmp_path)

    response = client.get("/api/sessions/never-started/question-audio")

    assert response.status_code == 404


def test_question_audio_returns_wav_bytes(mocker, tmp_path):
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.sessions["sess-fixed-id"] = _FakeUI()
    fake.synthesize_return = b"RIFF....WAVEfake"

    response = client.get("/api/sessions/sess-fixed-id/question-audio")

    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/wav"
    assert response.content == b"RIFF....WAVEfake"
    assert fake.synthesize_calls == ["Why is this a dataclass?"]


def test_question_audio_not_awaiting_answer_returns_409(mocker, tmp_path):
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.sessions["sess-fixed-id"] = _FakeUI(stage="working")

    response = client.get("/api/sessions/sess-fixed-id/question-audio")

    assert response.status_code == 409
    assert fake.synthesize_calls == []


def test_question_audio_voice_unavailable_returns_503(mocker, tmp_path):
    from viva.voice_io import VoiceDependencyError

    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.sessions["sess-fixed-id"] = _FakeUI()
    fake.synthesize_exc = VoiceDependencyError("Voice mode is disabled on this server.")

    response = client.get("/api/sessions/sess-fixed-id/question-audio")

    assert response.status_code == 503


# -- POST /api/sessions/{id}/answer-audio ---------------------------------

def test_answer_audio_unknown_session_returns_404(mocker, tmp_path):
    client, _fake = _client_with_fake_registry(mocker, tmp_path)

    response = client.post("/api/sessions/never-started/answer-audio", content=b"\x00\x00")

    assert response.status_code == 404


def test_answer_audio_success_returns_transcribed_text_without_submitting(mocker, tmp_path):
    # Real-world UX fix (docs/system-design/
    # 17-phase-12-web-voice-io-design.md §17.8): this route used to call
    # ui.submit_answer() itself, so a misheard word was already
    # submitted before the person had any chance to see or correct it.
    # It now only transcribes -- the frontend puts the text in the
    # answer textarea for review, and the existing POST .../answer route
    # is what actually submits it.
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    ui = _FakeUI()
    fake.sessions["sess-fixed-id"] = ui
    fake.transcribe_return = "the transcribed answer"

    response = client.post("/api/sessions/sess-fixed-id/answer-audio", content=b"\x01\x02\x03\x04")

    assert response.status_code == 200
    assert response.json() == {"text": "the transcribed answer"}
    assert ui.answers == []  # not submitted by this route
    (pcm_seen, timer_seen), = fake.transcribe_calls
    assert pcm_seen == b"\x01\x02\x03\x04"
    assert timer_seen == ui.timer  # the session's own timer, passed through for exclusion


def test_answer_audio_no_speech_detected_returns_422(mocker, tmp_path):
    client, fake = _client_with_fake_registry(mocker, tmp_path)
    ui = _FakeUI()
    fake.sessions["sess-fixed-id"] = ui
    fake.transcribe_return = None

    response = client.post("/api/sessions/sess-fixed-id/answer-audio", content=b"\x00\x00")

    assert response.status_code == 422
    assert ui.answers == []


def test_answer_audio_voice_unavailable_returns_503(mocker, tmp_path):
    from viva.voice_io import VoiceDependencyError

    client, fake = _client_with_fake_registry(mocker, tmp_path)
    fake.sessions["sess-fixed-id"] = _FakeUI()
    fake.transcribe_exc = VoiceDependencyError("Voice mode is disabled on this server.")

    response = client.post("/api/sessions/sess-fixed-id/answer-audio", content=b"\x00\x00")

    assert response.status_code == 503


# -- GET /api/sessions (real SessionStore) -----------------------------------

def test_list_sessions_reads_real_store(mocker, tmp_path):
    config = _config(tmp_path)
    store = SessionStore(config.session_db_path)
    store.create_session("sess1", "https://github.com/o/r", "main", "demo", 1800)
    store.close()
    mocker.patch("viva.web.app.SessionRegistry", return_value=_FakeRegistry(config))
    client = TestClient(create_app(config))

    response = client.get("/api/sessions")

    assert response.status_code == 200
    ids = [s["session_id"] for s in response.json()]
    assert ids == ["sess1"]


def test_list_sessions_resumable_field_matches_orchestrator_validation(mocker, tmp_path):
    # Regression test: the sessions list used to compute "can this be
    # resumed" purely on the frontend (status != COMPLETE/FAILED), which
    # didn't match Orchestrator.resume()'s own, stricter validation --
    # a session interrupted mid-setup (e.g. ANALYZING) showed a "Resume"
    # button that could only ever 409 (confirmed against a real
    # `viva serve` run's log, this session). `resumable` now comes
    # straight from orchestrator.is_resumable(), the same check
    # resume() itself applies.
    config = _config(tmp_path)
    store = SessionStore(config.session_db_path)
    store.create_session("mid-setup", "https://github.com/o/r", None, None, 1800)
    store.update_status("mid-setup", "ANALYZING")
    store.create_session("live", "https://github.com/o/r", None, None, 1800)
    store.update_status("live", "IN_PROGRESS")
    store.close()
    mocker.patch("viva.web.app.SessionRegistry", return_value=_FakeRegistry(config))
    client = TestClient(create_app(config))

    response = client.get("/api/sessions")

    resumable_by_id = {s["session_id"]: s["resumable"] for s in response.json()}
    assert resumable_by_id == {"mid-setup": False, "live": True}


# -- GET /api/sessions/{id}/report (real SessionStore/ReportBuilder) --------

def _seed_completed_session(db_path: str, profile_path: str = "/tmp/p.json") -> None:
    store = SessionStore(db_path)
    store.create_session("sess1", "https://github.com/o/r", "main", "demo", 1800)
    store.set_pipeline_artifacts(
        "sess1", repo_slug="o/r", commit_sha="abc123def456",
        collection_name="o--r-abc123def456", profile_path=profile_path,
    )
    store.save_plan("sess1", [QuestionPlanItem(id="q1", category="architecture", target_module=None)])
    store.record_question_asked("sess1", "q1", "How does the Orchestrator work?", [])
    store.record_answer("sess1", "q1", "It mediates every component.")
    record = EvaluationRecord(
        classification="correct", summary="Correctly described the mediator role.",
        cited_file="src/viva/orchestrator.py",
        did_well=["Named the Orchestrator's mediator role correctly."],
        missed=[], did_wrong=[], improvement="None needed.", needs_review=False,
    )
    store.set_eval_complete("sess1", "q1", record.model_dump_json(), needs_review=False)
    store.update_status("sess1", "COMPLETE")
    store.close()


def _app_client(mocker, tmp_path) -> TestClient:
    config = _config(tmp_path)
    mocker.patch("viva.web.app.SessionRegistry", return_value=_FakeRegistry(config))
    return TestClient(create_app(config))


def _app_client_with_host(mocker, tmp_path, host: str) -> tuple[TestClient, str | None]:
    # docs/system-design/21-phase-15-serve-authentication-design.md
    # §21.7 -- returns the client plus whatever token create_app()
    # generated (None for a loopback host), since the tests below need
    # to assert against the real token value, not just its presence.
    config = _config(tmp_path)
    mocker.patch("viva.web.app.SessionRegistry", return_value=_FakeRegistry(config))
    web_app = create_app(config, host=host)
    return TestClient(web_app), web_app.state.viva_token


def test_report_not_found_returns_404(mocker, tmp_path):
    client = _app_client(mocker, tmp_path)

    response = client.get("/api/sessions/does-not-exist/report")

    assert response.status_code == 404


def test_report_incomplete_without_allow_partial_returns_409(mocker, tmp_path):
    config = _config(tmp_path)
    store = SessionStore(config.session_db_path)
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.update_status("sess1", "IN_PROGRESS")
    store.close()
    client = _app_client(mocker, tmp_path)

    response = client.get("/api/sessions/sess1/report")

    assert response.status_code == 409


def test_report_bad_format_returns_400(mocker, tmp_path):
    _seed_completed_session(_config(tmp_path).session_db_path)
    client = _app_client(mocker, tmp_path)

    response = client.get("/api/sessions/sess1/report?format=xml")

    assert response.status_code == 400


def test_report_markdown_default(mocker, tmp_path):
    config = _config(tmp_path)
    _seed_completed_session(config.session_db_path)
    mocker.patch("viva.web.app.SessionRegistry", return_value=_FakeRegistry(config))
    client = TestClient(create_app(config))

    response = client.get("/api/sessions/sess1/report")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")
    assert "# Viva Report" in response.text


def test_report_json_format(mocker, tmp_path):
    config = _config(tmp_path)
    _seed_completed_session(config.session_db_path)
    mocker.patch("viva.web.app.SessionRegistry", return_value=_FakeRegistry(config))
    client = TestClient(create_app(config))

    response = client.get("/api/sessions/sess1/report?format=json")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["session_id"] == "sess1"


def test_report_html_format(mocker, tmp_path):
    config = _config(tmp_path)
    _seed_completed_session(config.session_db_path)
    mocker.patch("viva.web.app.SessionRegistry", return_value=_FakeRegistry(config))
    client = TestClient(create_app(config))

    response = client.get("/api/sessions/sess1/report?format=html")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "<h1>Viva Report" in response.text
    assert "<html" not in response.text.lower()  # fragment, not a full page


def test_report_download_sets_content_disposition(mocker, tmp_path):
    config = _config(tmp_path)
    _seed_completed_session(config.session_db_path)
    mocker.patch("viva.web.app.SessionRegistry", return_value=_FakeRegistry(config))
    client = TestClient(create_app(config))

    md_response = client.get("/api/sessions/sess1/report?format=md&download=true")
    json_response = client.get("/api/sessions/sess1/report?format=json&download=true")

    assert md_response.headers["content-disposition"] == 'attachment; filename="report-o-r_session_sess1.md"'
    assert json_response.headers["content-disposition"] == 'attachment; filename="report-o-r_session_sess1.json"'


def test_report_without_download_has_no_content_disposition(mocker, tmp_path):
    config = _config(tmp_path)
    _seed_completed_session(config.session_db_path)
    mocker.patch("viva.web.app.SessionRegistry", return_value=_FakeRegistry(config))
    client = TestClient(create_app(config))

    response = client.get("/api/sessions/sess1/report?format=md")

    assert "content-disposition" not in response.headers


# -- POST /api/cleanup (real SessionStore/VectorStore) -----------------------

def test_cleanup_invalid_older_than_returns_400(mocker, tmp_path):
    client = _app_client(mocker, tmp_path)

    response = client.post("/api/cleanup", json={"older_than": 0})

    assert response.status_code == 400


def test_cleanup_removes_nothing_on_empty_store(mocker, tmp_path):
    client = _app_client(mocker, tmp_path)

    response = client.post("/api/cleanup", json={})

    assert response.status_code == 200
    body = response.json()
    assert body["sessions_removed"] == []
    assert body["is_empty"] is True


def test_cleanup_purge_all_removes_existing_session(mocker, tmp_path):
    config = _config(tmp_path)
    store = SessionStore(config.session_db_path)
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.close()
    client = _app_client(mocker, tmp_path)

    response = client.post("/api/cleanup", json={"all": True})

    assert response.status_code == 200
    assert response.json()["sessions_removed"] == ["sess1"]


# -- static frontend -----------------------------------------------------------

def test_root_serves_index_html(mocker, tmp_path):
    client = _app_client(mocker, tmp_path)

    response = client.get("/")

    assert response.status_code == 200
    assert "viva room" in response.text


def test_static_assets_referenced_by_index_html_are_served(mocker, tmp_path):
    # Regression test for a real bug: app.py used to mount StaticFiles at
    # "/" (html=True), which serves index.html at "/" but does *not*
    # register a /static prefix -- so index.html's own <link>/<script>
    # references to /static/style.css and /static/app.js 404'd, even
    # though GET / itself returned 200. Confirmed against a real
    # `viva serve` run (this session): 200 on GET /, 404 on both asset
    # requests.
    client = _app_client(mocker, tmp_path)

    css = client.get("/static/style.css")
    js = client.get("/static/app.js")
    # voice-worklet.js (Phase 12) is fetched dynamically by app.js via
    # audioContext.audioWorklet.addModule(), not referenced from
    # index.html directly -- covered by the same StaticFiles mount, but
    # worth its own assertion since a 404 here would only ever surface
    # at runtime inside a browser's voice-recording attempt, not on page
    # load.
    worklet = client.get("/static/voice-worklet.js")

    assert css.status_code == 200
    assert js.status_code == 200
    assert worklet.status_code == 200


def test_favicon_served_at_root_favicon_ico(mocker, tmp_path):
    # Browsers request /favicon.ico directly, independent of index.html's
    # <link rel="icon"> tag -- without this route it 404s even though
    # GET / itself works fine (confirmed in a real `viva serve` run).
    client = _app_client(mocker, tmp_path)

    response = client.get("/favicon.ico")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")
    assert b"<svg" in response.content


def test_favicon_svg_is_well_formed_xml(mocker, tmp_path):
    # Regression test for a real bug: a double hyphen inside an XML/SVG
    # comment makes the whole file invalid XML per spec (only allowed as
    # the opening/closing comment delimiters, never in the body) -- but
    # FastAPI/StaticFiles happily serves the raw bytes over HTTP
    # regardless, since serving never validates well-formedness. The
    # favicon.ico/.svg 404 fix's own routes/status/content-type all
    # checked out fine while the actual SVG content was silently
    # invalid -- some browsers' SVG decoders refuse to render a
    # malformed file with no network-visible error at all, which is
    # exactly what happened here: confirmed for real with a strict XML
    # parser raising "not well-formed" at the exact double hyphen.
    client = _app_client(mocker, tmp_path)

    response = client.get("/static/favicon.svg")

    ET.fromstring(response.content)  # raises ParseError if malformed


# -- Phase 15: /api/* token auth for non-loopback binds (docs/system-
# design/19-panel-review-findings-2026-09.md §19.4.1, docs/system-
# design/21-phase-15-serve-authentication-design.md) -----------------


def test_requires_auth_false_for_loopback_hosts():
    assert _requires_auth("127.0.0.1") is False
    assert _requires_auth("localhost") is False
    assert _requires_auth("::1") is False


def test_requires_auth_true_for_non_loopback_hosts():
    assert _requires_auth("0.0.0.0") is True
    assert _requires_auth("192.168.1.42") is True


def test_default_create_app_call_sites_have_no_token(mocker, tmp_path):
    # All 9 pre-Phase-15 create_app(config) call sites in this file omit
    # `host` entirely -- confirms that shape still means "no auth",
    # matching every other test in this file that never touches auth.
    config = _config(tmp_path)
    mocker.patch("viva.web.app.SessionRegistry", return_value=_FakeRegistry(config))
    web_app = create_app(config)

    assert web_app.state.viva_token is None


def test_api_request_without_token_returns_401_on_non_loopback_bind(mocker, tmp_path):
    client, token = _app_client_with_host(mocker, tmp_path, host="0.0.0.0")
    assert token is not None  # sanity check the fixture actually generated one

    response = client.get("/api/sessions")

    assert response.status_code == 401


def test_api_request_with_wrong_token_returns_401(mocker, tmp_path):
    client, _token = _app_client_with_host(mocker, tmp_path, host="0.0.0.0")

    response = client.get("/api/sessions", headers={"X-Viva-Token": "definitely-wrong"})

    assert response.status_code == 401


def test_api_request_with_correct_header_token_succeeds(mocker, tmp_path):
    client, token = _app_client_with_host(mocker, tmp_path, host="0.0.0.0")

    response = client.get("/api/sessions", headers={"X-Viva-Token": token})

    assert response.status_code == 200


def test_api_request_with_correct_query_param_token_succeeds(mocker, tmp_path):
    # Covers the report-download-link case (app.js §21.6) without
    # actually exercising browser navigation here.
    client, token = _app_client_with_host(mocker, tmp_path, host="0.0.0.0")

    response = client.get(f"/api/sessions?token={token}")

    assert response.status_code == 200


def test_index_and_static_reachable_without_token_even_non_loopback(mocker, tmp_path):
    # §21.5 -- the token boundary is /api/* only; the browser has to
    # load index.html/app.js before any JS-driven auth can run at all.
    client, _token = _app_client_with_host(mocker, tmp_path, host="0.0.0.0")

    assert client.get("/").status_code == 200
    assert client.get("/favicon.ico").status_code == 200
    assert client.get("/static/app.js").status_code == 200


def test_index_embeds_real_token_when_request_already_supplies_it(mocker, tmp_path):
    client, token = _app_client_with_host(mocker, tmp_path, host="0.0.0.0")

    response = client.get(f"/?token={token}")

    assert f'window.__VIVA_TOKEN__ = "{token}";' in response.text


def test_index_does_not_leak_token_to_a_request_without_one(mocker, tmp_path):
    # Regression test for a real bug caught during Phase 15's manual
    # verification: an earlier version of index() embedded the real
    # token into every response to `/`, regardless of whether the
    # request itself supplied it. Since `/` is deliberately left
    # unauthenticated (§21.5), that meant anyone could load the bare
    # URL with no token at all and read the real secret straight out of
    # the page source -- the ?token= requirement on the printed link
    # was cosmetic, not enforced. This is the case that must never
    # embed the real token: a bare GET / with no query param.
    client, token = _app_client_with_host(mocker, tmp_path, host="0.0.0.0")

    response = client.get("/")

    assert 'window.__VIVA_TOKEN__ = "";' in response.text
    assert token not in response.text


def test_index_does_not_leak_token_to_a_request_with_the_wrong_one(mocker, tmp_path):
    client, token = _app_client_with_host(mocker, tmp_path, host="0.0.0.0")

    response = client.get("/?token=definitely-wrong")

    assert 'window.__VIVA_TOKEN__ = "";' in response.text
    assert token not in response.text


def test_index_embeds_empty_token_for_default_loopback_bind(mocker, tmp_path):
    # Proves the "no behavior change on the default path" claim in
    # §21.6, not just that the placeholder substitution ran at all.
    client = _app_client(mocker, tmp_path)

    response = client.get("/")

    assert 'window.__VIVA_TOKEN__ = "";' in response.text


# -- Phase 26: token hardening (docs/system-design/31-phase-26-followups-
# design.md §31.3) -----------------------------------------------------------

from viva.web.app import resolve_access_token  # noqa: E402

_FIXED_TOKEN = "a-fixed-token-0123456789"


def _client_with_token(mocker, tmp_path, host: str, token: str | None):
    config = _config(tmp_path)
    mocker.patch("viva.web.app.SessionRegistry", return_value=_FakeRegistry(config))
    web_app = create_app(config, host=host, token=token)
    return TestClient(web_app), web_app


@pytest.mark.parametrize("value", [None, "", "   ", "\t\n"])
def test_blank_access_token_means_generate_one(value):
    assert resolve_access_token(value) is None


def test_access_token_is_stripped_and_returned():
    assert resolve_access_token(f"  {_FIXED_TOKEN}\n") == _FIXED_TOKEN


def test_too_short_access_token_is_rejected_without_echoing_it():
    with pytest.raises(ValueError) as excinfo:
        resolve_access_token("short-secret")
    assert "at least 16" in str(excinfo.value)
    assert "short-secret" not in str(excinfo.value)


@pytest.mark.parametrize("value", ['abcdefghijklmnop"; alert(1)//', "abcdefghijklmnop</script>", "abcdefghijklmnop qrstuvwx", "abcdefghijklmnop\\x"])
def test_access_token_with_characters_that_could_break_out_of_the_page_is_rejected(value):
    with pytest.raises(ValueError) as excinfo:
        resolve_access_token(value)
    assert value not in str(excinfo.value)


def test_a_configured_token_is_used_instead_of_a_random_one(mocker, tmp_path):
    client, web_app = _client_with_token(mocker, tmp_path, "0.0.0.0", _FIXED_TOKEN)

    assert web_app.state.viva_token == _FIXED_TOKEN
    assert client.get("/api/sessions").status_code == 401
    assert client.get("/api/sessions", headers={"X-Viva-Token": _FIXED_TOKEN}).status_code == 200


def test_a_configured_token_turns_auth_on_even_for_a_loopback_bind(mocker, tmp_path):
    client, web_app = _client_with_token(mocker, tmp_path, "127.0.0.1", _FIXED_TOKEN)

    assert web_app.state.viva_token == _FIXED_TOKEN
    assert client.get("/api/sessions").status_code == 401
    assert client.get("/api/sessions", headers={"X-Viva-Token": _FIXED_TOKEN}).status_code == 200


def test_loopback_without_a_configured_token_still_has_no_auth(mocker, tmp_path):
    client, web_app = _client_with_token(mocker, tmp_path, "127.0.0.1", None)

    assert web_app.state.viva_token is None
    assert client.get("/api/sessions").status_code == 200


def test_index_embeds_a_configured_token_only_when_the_request_proves_it(mocker, tmp_path):
    client, _ = _client_with_token(mocker, tmp_path, "0.0.0.0", _FIXED_TOKEN)

    assert _FIXED_TOKEN in client.get(f"/?token={_FIXED_TOKEN}").text
    assert _FIXED_TOKEN not in client.get("/").text
    assert _FIXED_TOKEN not in client.get("/?token=wrong-wrong-wrong-1").text


@pytest.mark.parametrize("path", ["/", "/api/sessions", "/static/app.js"])
def test_security_headers_are_on_every_kind_of_response(mocker, tmp_path, path):
    client, _ = _client_with_token(mocker, tmp_path, "127.0.0.1", None)

    response = client.get(path)

    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"


@pytest.mark.parametrize("path, expect_no_store", [("/", True), ("/api/sessions", True), ("/static/app.js", False)])
def test_cache_control_no_store_only_where_the_token_or_session_data_can_be(mocker, tmp_path, path, expect_no_store):
    client, _ = _client_with_token(mocker, tmp_path, "127.0.0.1", None)

    response = client.get(path)

    assert (response.headers.get("Cache-Control") == "no-store") is expect_no_store


def test_unauthorized_response_also_carries_the_security_headers(mocker, tmp_path):
    client, _ = _client_with_token(mocker, tmp_path, "0.0.0.0", _FIXED_TOKEN)

    response = client.get("/api/sessions")

    assert response.status_code == 401
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"


def test_report_includes_the_grammar_fallback_note(mocker, tmp_path):
    # Phase 32: same note as the CLI report, in every web format.
    config = _config(tmp_path)
    profile = tmp_path / "profile.json"
    profile.write_text(
        '{"analysis_stats": {"files_analyzed": 2, "line_window_fallback": 2, '
        '"grammar_unavailable_by_language": {"go": 2}}}',
        encoding="utf-8",
    )
    _seed_completed_session(config.session_db_path, profile_path=str(profile))
    mocker.patch("viva.web.app.SessionRegistry", return_value=_FakeRegistry(config))
    client = TestClient(create_app(config))

    as_json = client.get("/api/sessions/sess1/report?format=json").json()
    as_html = client.get("/api/sessions/sess1/report?format=html").text
    as_md = client.get("/api/sessions/sess1/report").text

    assert as_json["analysis_notes"] == [
        "2 file(s) used line-window extraction because the tree-sitter grammar for go could not be downloaded"
    ]
    assert "<dt>Analysis</dt>" in as_html
    assert "**Analysis:**" in as_md
