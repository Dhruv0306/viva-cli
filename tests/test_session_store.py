import pytest

from viva.questiongen.models import QuestionPlanItem
from viva.storage.session_store import (
    ANSWERED,
    ASKED,
    PENDING,
    SKIPPED_NO_GROUNDING,
    SessionStore,
)


@pytest.fixture
def store(tmp_path):
    s = SessionStore(str(tmp_path / "viva.db"))
    yield s
    s.close()


def _plan_items():
    return [
        QuestionPlanItem(id="q1", category="architecture", target_module=None),
        QuestionPlanItem(id="q2", category="implementation_detail", target_module="core"),
    ]


def test_create_session_sets_ingesting_status(store):
    store.create_session("sess1", repo_url="https://github.com/o/r", branch="main",
                          session_name="demo", duration_seconds=1800)
    record = store.get_session("sess1")
    assert record is not None
    assert record.status == "INGESTING"
    assert record.repo_url == "https://github.com/o/r"
    assert record.repo_slug is None  # not known yet, per create_session's contract
    assert record.duration_seconds == 1800


def test_get_session_missing_returns_none(store):
    assert store.get_session("nope") is None


def test_set_pipeline_artifacts_updates_fields(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.set_pipeline_artifacts(
        "sess1", repo_slug="o/r", commit_sha="abc123",
        collection_name="o--r-abc123", profile_path="/tmp/profile.json",
    )
    record = store.get_session("sess1")
    assert record.repo_slug == "o/r"
    assert record.commit_sha == "abc123"
    assert record.collection_name == "o--r-abc123"
    assert record.profile_path == "/tmp/profile.json"


def test_update_status_changes_status(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.update_status("sess1", "ANALYZING")
    assert store.get_session("sess1").status == "ANALYZING"


def test_set_failed_sets_status_and_message(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.set_failed("sess1", "clone failed: 404")
    record = store.get_session("sess1")
    assert record.status == "FAILED"
    assert record.error_message == "clone failed: 404"


def test_list_sessions_filters_by_status(store):
    store.create_session("sess1", "https://github.com/o/r1", None, None, 1800)
    store.create_session("sess2", "https://github.com/o/r2", None, None, 1800)
    store.update_status("sess2", "COMPLETE")

    all_sessions = store.list_sessions()
    assert {s.session_id for s in all_sessions} == {"sess1", "sess2"}

    complete_only = store.list_sessions(status="COMPLETE")
    assert [s.session_id for s in complete_only] == ["sess2"]


def test_save_plan_inserts_pending_items_in_order(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())

    pending = store.get_pending_plan_items("sess1")
    assert [p.question_id for p in pending] == ["q1", "q2"]
    assert all(p.status == PENDING for p in pending)
    assert pending[0].category == "architecture"
    assert pending[1].target_module == "core"


def test_save_plan_is_idempotent_for_same_question_id(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.save_plan("sess1", _plan_items())  # INSERT OR IGNORE -- no duplicate rows

    assert len(store.get_qa_records("sess1")) == 2


def test_record_question_asked_updates_status_and_grounding(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())

    store.record_question_asked("sess1", "q1", "How does X work?", ["chunk1", "chunk2"])

    records = {r.question_id: r for r in store.get_qa_records("sess1")}
    assert records["q1"].status == ASKED
    assert records["q1"].question_text == "How does X work?"
    assert records["q1"].grounding_chunk_ids == ["chunk1", "chunk2"]
    assert records["q1"].asked_at is not None
    # untouched item stays pending
    assert records["q2"].status == PENDING


def test_record_answer_updates_status_and_defers_eval(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.record_question_asked("sess1", "q1", "How does X work?", [])

    store.record_answer("sess1", "q1", "It works by doing Y.")

    record = {r.question_id: r for r in store.get_qa_records("sess1")}["q1"]
    assert record.status == ANSWERED
    assert record.answer_text == "It works by doing Y."
    assert record.answered_at is not None
    assert record.eval_status == "deferred"  # Phase 6: always deferred, see classification.py


def test_answered_item_no_longer_pending(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "answer")

    pending = store.get_pending_plan_items("sess1")
    assert [p.question_id for p in pending] == ["q2"]


def test_mark_item_status_skips_without_asking(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())

    store.mark_item_status("sess1", "q2", SKIPPED_NO_GROUNDING)

    pending = store.get_pending_plan_items("sess1")
    assert [p.question_id for p in pending] == ["q1"]
    record = {r.question_id: r for r in store.get_qa_records("sess1")}["q2"]
    assert record.status == SKIPPED_NO_GROUNDING
    assert record.question_text is None  # never generated



def test_mark_item_status_keeps_the_text_of_a_skipped_question_when_given(store):
    """Phase 29 (docs/system-design/34-phase-29-skipped-text-and-non-answer-
    report-design.md §34.2): a skipped duplicate was generated but never
    asked, so without this its text is lost."""
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())

    store.mark_item_status("sess1", "q2", "skipped_duplicate_question", question_text="What does X do?")

    record = {r.question_id: r for r in store.get_qa_records("sess1")}["q2"]
    assert record.status == "skipped_duplicate_question"
    assert record.question_text == "What does X do?"
    assert record.asked_at is None  # still never asked


def test_mark_item_status_without_text_leaves_an_existing_text_alone(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.mark_item_status("sess1", "q2", "skipped_duplicate_question", question_text="Original text?")

    store.mark_item_status("sess1", "q2", "skipped_time_collapse")

    record = {r.question_id: r for r in store.get_qa_records("sess1")}["q2"]
    assert record.status == "skipped_time_collapse"
    assert record.question_text == "Original text?"


def test_add_followup_item_appears_as_pending(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())

    followup = QuestionPlanItem(
        id="q1_f1", category="architecture", target_module=None, is_followup_of="q1",
    )
    store.add_followup_item("sess1", followup)

    pending_ids = {p.question_id for p in store.get_pending_plan_items("sess1")}
    assert "q1_f1" in pending_ids
    record = {r.question_id: r for r in store.get_qa_records("sess1")}["q1_f1"]
    assert record.is_followup_of == "q1"


def test_get_qa_records_empty_for_unknown_session(store):
    assert store.get_qa_records("nope") == []


def test_requeue_orphaned_asked_items_resets_asked_to_pending(store):
    """Regression test for a real-world bug: a session crashed while a
    question was on screen (asked, never answered). On resume, that item
    was stuck at 'asked' forever -- get_pending_plan_items() never
    revisits it. Found running `viva resume` on an interrupted session
    against github.com/Dhruv0306/throttle4j."""
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.record_question_asked("sess1", "q1", "Q1 text", ["chunk1"])
    # q1 is now 'asked' but never answered -- simulates the crash.

    requeued = store.requeue_orphaned_asked_items("sess1")

    assert requeued == 1
    record = {r.question_id: r for r in store.get_qa_records("sess1")}["q1"]
    assert record.status == PENDING
    # question_text/grounding preserved -- no need to regenerate.
    assert record.question_text == "Q1 text"
    assert record.grounding_chunk_ids == ["chunk1"]
    pending_ids = {p.question_id for p in store.get_pending_plan_items("sess1")}
    assert "q1" in pending_ids


def test_requeue_orphaned_asked_items_leaves_answered_items_alone(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "an answer")

    requeued = store.requeue_orphaned_asked_items("sess1")

    assert requeued == 0
    assert {r.question_id: r for r in store.get_qa_records("sess1")}["q1"].status == ANSWERED


def test_requeue_orphaned_asked_items_returns_zero_when_none_orphaned(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())

    assert store.requeue_orphaned_asked_items("sess1") == 0


def test_get_qa_record_returns_single_row(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.record_question_asked("sess1", "q1", "How does X work?", ["chunk1"])

    record = store.get_qa_record("sess1", "q1")

    assert record is not None
    assert record.question_text == "How does X work?"
    assert record.grounding_chunk_ids == ["chunk1"]


def test_get_qa_record_returns_none_for_unknown_question(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())

    assert store.get_qa_record("sess1", "nope") is None


def test_set_eval_classified_updates_status_and_json(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "an answer")

    store.set_eval_classified("sess1", "q1", '{"classification": "correct"}')

    record = store.get_qa_record("sess1", "q1")
    assert record.eval_status == "classified"
    assert record.eval_json == '{"classification": "correct"}'


def test_set_eval_feedback_pending_updates_status_only(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "an answer")
    store.set_eval_classified("sess1", "q1", '{"classification": "correct"}')

    store.set_eval_feedback_pending("sess1", "q1")

    record = store.get_qa_record("sess1", "q1")
    assert record.eval_status == "feedback_pending"
    assert record.eval_json == '{"classification": "correct"}'  # untouched


def test_set_eval_complete_sets_complete_status_when_not_needs_review(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "an answer")

    store.set_eval_complete("sess1", "q1", '{"classification": "correct", "did_well": []}', needs_review=False)

    record = store.get_qa_record("sess1", "q1")
    assert record.eval_status == "complete"
    assert record.eval_json == '{"classification": "correct", "did_well": []}'


def test_set_eval_complete_sets_needs_review_status_when_flagged(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "an answer")

    store.set_eval_complete("sess1", "q1", '{"classification": "incorrect"}', needs_review=True)

    assert store.get_qa_record("sess1", "q1").eval_status == "needs_review"


def test_mark_eval_needs_review_preserves_existing_eval_json(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "an answer")
    store.set_eval_classified("sess1", "q1", '{"classification": "partial"}')

    store.mark_eval_needs_review("sess1", "q1")

    record = store.get_qa_record("sess1", "q1")
    assert record.eval_status == "needs_review"
    assert record.eval_json == '{"classification": "partial"}'


def test_get_records_needing_feedback_returns_classified_and_feedback_pending_only(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "answer 1")
    store.record_question_asked("sess1", "q2", "Q2 text", [])
    store.record_answer("sess1", "q2", "answer 2")

    store.set_eval_classified("sess1", "q1", '{"classification": "correct"}')
    # q2 stays 'deferred' -- never even reached call #1.

    needing_feedback = store.get_records_needing_feedback("sess1")

    assert [r.question_id for r in needing_feedback] == ["q1"]


def test_get_records_needing_feedback_includes_feedback_pending(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "answer 1")
    store.set_eval_classified("sess1", "q1", '{"classification": "correct"}')
    store.set_eval_feedback_pending("sess1", "q1")

    needing_feedback = store.get_records_needing_feedback("sess1")

    assert [r.question_id for r in needing_feedback] == ["q1"]


def test_get_records_needing_feedback_excludes_terminal_states(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.record_question_asked("sess1", "q1", "Q1 text", [])
    store.record_answer("sess1", "q1", "answer 1")
    store.set_eval_complete("sess1", "q1", '{"classification": "correct"}', needs_review=False)

    assert store.get_records_needing_feedback("sess1") == []


# -- delete_session (docs/plan.md Phase 9, NFR7,
# docs/system-design/14-phase-9-polish-design.md Sec14.7) --------------------


def test_delete_session_removes_session_row(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)

    store.delete_session("sess1")

    assert store.get_session("sess1") is None


def test_delete_session_removes_qa_records(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.save_plan("sess1", _plan_items())

    store.delete_session("sess1")

    assert store.get_qa_records("sess1") == []


def test_delete_session_leaves_other_sessions_intact(store):
    store.create_session("sess1", "https://github.com/o/r", None, None, 1800)
    store.create_session("sess2", "https://github.com/o/r2", None, None, 1800)
    store.save_plan("sess1", _plan_items())
    store.save_plan("sess2", _plan_items())

    store.delete_session("sess1")

    assert store.get_session("sess1") is None
    assert store.get_session("sess2") is not None
    assert len(store.get_qa_records("sess2")) == 2


def test_delete_session_missing_id_is_a_noop(store):
    # No prior session with this id -- should not raise.
    store.delete_session("does-not-exist")

    assert store.get_session("does-not-exist") is None
