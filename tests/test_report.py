"""Tests for viva.report -- pure-dataclass fixtures, no DB/LLM, per
docs/system-design/13-phase-8-report-design.md §13.2/§13.8.
"""
from __future__ import annotations

import dataclasses
import json

import pytest

from viva.report import ReportBuilder, load_analysis_notes, render_html, render_json, render_markdown
from viva.schemas import EvaluationRecord, MissedPoint
from viva.storage.session_store import QARecordRow, SessionRecord


def _session(**overrides) -> SessionRecord:
    values = dict(
        session_id="sess-1",
        repo_url="https://github.com/owner/repo",
        repo_slug="owner/repo",
        commit_sha="abc123def456",
        branch="main",
        session_name=None,
        status="COMPLETE",
        duration_seconds=1800,
        collection_name="owner-repo-abc123",
        profile_path="/tmp/profile.json",
        error_message=None,
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:30:00+00:00",
    )
    values.update(overrides)
    return SessionRecord(**values)


def _qa(question_id: str, category: str, status: str, eval_record: EvaluationRecord | None, **overrides) -> QARecordRow:
    values = dict(
        session_id="sess-1",
        question_id=question_id,
        category=category,
        target_module=None,
        target_file=None,
        architecture_topic=None,
        is_followup_of=None,
        question_text=f"Question {question_id}?",
        grounding_chunk_ids=[],
        status=status,
        answer_text="an answer" if status == "answered" else None,
        asked_at="2026-01-01T00:05:00+00:00" if status != "pending" else None,
        answered_at="2026-01-01T00:06:00+00:00" if status == "answered" else None,
        eval_status="complete" if eval_record else "deferred",
        eval_json=eval_record.model_dump_json() if eval_record else None,
    )
    values.update(overrides)
    return QARecordRow(**values)


def _record(classification: str, **overrides) -> EvaluationRecord:
    values = dict(
        classification=classification,
        summary="A verdict summary.",
        cited_file="src/module.py",
        did_well=[],
        missed=[],
        did_wrong=[],
        improvement="Study X more.",
        needs_review=False,
    )
    values.update(overrides)
    return EvaluationRecord(**values)


def test_build_counts_only_answered_records():
    session = _session()
    qa_records = [
        _qa("q1", "architecture", "answered", _record("correct", did_well=["Explained the state machine well."])),
        _qa("q2", "testing", "pending", None, question_text=None),
        _qa("q3", "testing", "skipped_no_grounding", None, question_text=None),
    ]

    report = ReportBuilder().build(session, qa_records)

    assert report.total_questions == 3
    assert report.answered_count == 1
    assert report.classification_counts == {"correct": 1}


def test_strengths_pulled_from_correct_and_partial():
    session = _session()
    qa_records = [
        _qa("q1", "architecture", "answered", _record("correct", did_well=["Clear on the Orchestrator boundary."])),
        _qa("q2", "testing", "answered", _record("partial", did_well=["Knew the fixture repos used."])),
        _qa("q3", "rag", "answered", _record("incorrect", did_well=["Should not appear."])),
    ]

    report = ReportBuilder().build(session, qa_records)

    assert "Clear on the Orchestrator boundary." in report.strengths
    assert "Knew the fixture repos used." in report.strengths
    assert "Should not appear." not in report.strengths


def test_weaknesses_pulled_from_partial_and_incorrect_missed_and_did_wrong():
    session = _session()
    qa_records = [
        _qa(
            "q1",
            "rag",
            "answered",
            _record(
                "partial",
                missed=[MissedPoint(point="Didn't mention Chroma collection keying", cited_file="src/viva/indexer/store.py")],
            ),
        ),
        _qa(
            "q2",
            "evaluation",
            "answered",
            _record(
                "incorrect",
                did_wrong=[MissedPoint(point="Claimed evaluation runs synchronously", cited_file=None)],
            ),
        ),
        _qa("q3", "ingestion", "answered", _record("correct", did_well=["Fine."])),
    ]

    report = ReportBuilder().build(session, qa_records)

    assert "Didn't mention Chroma collection keying (src/viva/indexer/store.py)" in report.weaknesses
    assert "Claimed evaluation runs synchronously" in report.weaknesses


def test_topics_to_revisit_ranked_by_frequency_then_first_appearance():
    session = _session()
    qa_records = [
        _qa("q1", "rag", "answered", _record("partial")),
        _qa("q2", "evaluation", "answered", _record("incorrect")),
        _qa("q3", "rag", "answered", _record("incorrect")),
        _qa("q4", "architecture", "answered", _record("correct")),
    ]

    report = ReportBuilder().build(session, qa_records)

    # "rag" appears twice, "evaluation" once, "architecture" not at all
    # (never partial/incorrect) -- rag first, then evaluation.
    assert report.topics_to_revisit == ["rag", "evaluation"]


def test_needs_review_excluded_from_rollups_but_counted_and_listed():
    session = _session()
    qa_records = [
        _qa(
            "q1",
            "rag",
            "answered",
            _record(
                "partial",
                needs_review=True,
                missed=[MissedPoint(point="Should not leak into weaknesses", cited_file=None)],
                did_well=["Should not leak into strengths"],
            ),
        ),
        _qa("q2", "rag", "answered", _record("correct", did_well=["Fine detail."])),
    ]

    report = ReportBuilder().build(session, qa_records)

    assert report.needs_review_count == 1
    assert "Should not leak into weaknesses" not in report.weaknesses
    assert "Should not leak into strengths" not in report.strengths
    assert "rag" not in report.topics_to_revisit  # needs_review doesn't feed topics either
    assert any(q.question_id == "q1" and q.needs_review for q in report.questions)


def test_answered_record_missing_eval_json_is_treated_as_needs_review():
    session = _session()
    qa_records = [_qa("q1", "rag", "answered", None)]

    report = ReportBuilder().build(session, qa_records)

    assert report.needs_review_count == 1
    assert report.questions[0].classification == "needs_review"


def test_coverage_notes_surface_unanswered_records_by_reason():
    """Root-caused against a real `viva start --duration 8` run against
    throttle4j: a session ran out of time budget with 10 questions
    answered and 1 planned-but-never-reached qa_record left at PENDING.
    That record was completely invisible in the report (not in the
    table, not counted anywhere, not explained) despite the design doc
    promising unanswered records are surfaced as a coverage note rather
    than silently dropped (§13.4). Reproduces that exact shape: 10
    answered + 1 pending, `total_questions=11`, `answered_count=10`.
    """
    session = _session()
    qa_records = [
        *[_qa(f"q{i}", "rag", "answered", _record("correct", did_well=[f"Point {i}"])) for i in range(1, 11)],
        _qa("q11", "architecture", "pending", None, question_text=None, answer_text=None, asked_at=None, answered_at=None, eval_status="deferred"),
    ]

    report = ReportBuilder().build(session, qa_records)

    assert report.total_questions == 11
    assert report.answered_count == 10
    assert report.coverage_notes == ["1 question planned but not reached before the session ended."]
    # The 11th record must not silently appear as an answered question.
    assert len(report.questions) == 10


def test_coverage_notes_group_multiple_reasons_and_pluralize():
    session = _session()
    qa_records = [
        _qa("q1", "rag", "answered", _record("correct")),
        _qa("q2", "architecture", "pending", None, question_text=None, answer_text=None, asked_at=None, answered_at=None, eval_status="deferred"),
        _qa("q3", "architecture", "pending", None, question_text=None, answer_text=None, asked_at=None, answered_at=None, eval_status="deferred"),
        _qa("q4", "testing", "skipped_time_collapse", None, question_text=None, answer_text=None, asked_at=None, answered_at=None, eval_status="deferred"),
    ]

    report = ReportBuilder().build(session, qa_records)

    assert report.coverage_notes == [
        "2 questions planned but not reached before the session ended.",
        "1 question skipped (time budget collapse).",
    ]


def test_render_markdown_shows_coverage_notes_indented_under_answered_line():
    session = _session()
    qa_records = [
        _qa("q1", "rag", "answered", _record("correct")),
        _qa("q2", "architecture", "pending", None, question_text=None, answer_text=None, asked_at=None, answered_at=None, eval_status="deferred"),
    ]
    report = ReportBuilder().build(session, qa_records)

    markdown = render_markdown(report)

    assert "1 question planned but not reached before the session ended." in markdown


def test_render_markdown_omits_coverage_notes_when_fully_answered():
    session = _session()
    qa_records = [_qa("q1", "rag", "answered", _record("correct"))]
    report = ReportBuilder().build(session, qa_records)

    markdown = render_markdown(report)

    assert "not reached before the session ended" not in markdown


def test_render_json_includes_coverage_notes():
    session = _session()
    qa_records = [
        _qa("q1", "rag", "answered", _record("correct")),
        _qa("q2", "architecture", "pending", None, question_text=None, answer_text=None, asked_at=None, answered_at=None, eval_status="deferred"),
    ]
    report = ReportBuilder().build(session, qa_records)

    payload = json.loads(render_json(report))

    assert payload["coverage_notes"] == ["1 question planned but not reached before the session ended."]


def test_coverage_notes_covers_asked_status_for_allow_partial_reports():
    """Copilot review catch: --allow-partial can render a report while a
    session is still IN_PROGRESS, where a qa_record can legitimately be
    at status='asked' (question shown, not yet answered). The first fix
    for the pending/skipped_* case only iterated over statuses in the
    known-reasons map, silently dropping 'asked' the exact same way the
    original bug dropped 'pending' -- see
    test_coverage_notes_never_drop_an_unrecognized_status for the
    general case this closes.
    """
    session = _session(status="IN_PROGRESS")
    qa_records = [
        _qa("q1", "rag", "answered", _record("correct")),
        _qa("q2", "architecture", "asked", None, question_text="Q2 text?", answer_text=None, answered_at=None, eval_status="deferred"),
    ]

    report = ReportBuilder().build(session, qa_records)

    assert report.coverage_notes == ["1 question asked but not yet answered (partial report)."]


def test_coverage_notes_never_drop_an_unrecognized_status():
    """A status outside the known pending/asked/skipped_* set (a stand-in
    for any future qa_records status this module doesn't know about yet)
    must still surface a note rather than silently vanishing -- the
    exact failure mode the coverage_notes feature exists to prevent."""
    session = _session()
    qa_records = [
        _qa("q1", "rag", "answered", _record("correct")),
        _qa("q2", "architecture", "some_future_status", None, question_text=None, answer_text=None, asked_at=None, answered_at=None, eval_status="deferred"),
    ]

    report = ReportBuilder().build(session, qa_records)

    assert report.coverage_notes == ["1 question in status 'some_future_status'."]


def test_coverage_notes_order_known_reasons_first_then_unknown_sorted():
    session = _session()
    qa_records = [
        _qa("q1", "rag", "answered", _record("correct")),
        _qa("q2", "a", "zzz_unknown", None, question_text=None, answer_text=None, asked_at=None, answered_at=None, eval_status="deferred"),
        _qa("q3", "a", "pending", None, question_text=None, answer_text=None, asked_at=None, answered_at=None, eval_status="deferred"),
        _qa("q4", "a", "aaa_unknown", None, question_text=None, answer_text=None, asked_at=None, answered_at=None, eval_status="deferred"),
    ]

    report = ReportBuilder().build(session, qa_records)

    assert report.coverage_notes == [
        "1 question planned but not reached before the session ended.",
        "1 question in status 'aaa_unknown'.",
        "1 question in status 'zzz_unknown'.",
    ]


def test_dedup_is_case_insensitive_and_capped(monkeypatch=None):
    session = _session()
    qa_records = [
        _qa("q1", "rag", "answered", _record("correct", did_well=["Same point.", "same point."])),
        *[
            _qa(f"q{i}", "rag", "answered", _record("correct", did_well=[f"Unique point {i}"]))
            for i in range(2, 15)
        ],
    ]

    report = ReportBuilder().build(session, qa_records, max_items_per_section=5)

    assert report.strengths.count("Same point.") == 1  # dedup collapses the near-duplicate
    assert len(report.strengths) == 5  # capped


def test_render_markdown_includes_header_and_sections():
    session = _session()
    qa_records = [_qa("q1", "rag", "answered", _record("correct", did_well=["Good grasp of chunking."]))]
    report = ReportBuilder().build(session, qa_records)

    markdown = render_markdown(report)

    assert "# Viva Report" in markdown
    assert "owner/repo" in markdown
    assert "## Strengths" in markdown
    assert "Good grasp of chunking." in markdown
    assert "## Weaknesses" in markdown
    assert "_None noted._" in markdown  # weaknesses section is empty here
    assert "## Topics to Revisit" in markdown
    assert "## Question-by-Question" in markdown


def test_render_json_round_trips_report_shape():
    session = _session()
    qa_records = [_qa("q1", "rag", "answered", _record("partial", missed=[MissedPoint(point="X", cited_file="f.py")]))]
    report = ReportBuilder().build(session, qa_records)

    payload = json.loads(render_json(report))

    assert payload["session_id"] == "sess-1"
    assert payload["repo_slug"] == "owner/repo"
    assert payload["answered_count"] == 1
    assert payload["questions"][0]["question_id"] == "q1"
    assert payload["questions"][0]["classification"] == "partial"


def test_render_html_includes_header_and_sections():
    session = _session()
    qa_records = [_qa("q1", "rag", "answered", _record("correct", did_well=["Good grasp of chunking."]))]
    report = ReportBuilder().build(session, qa_records)

    rendered = render_html(report)

    assert "<h1>Viva Report" in rendered
    assert "owner/repo" in rendered
    assert "<h2>Strengths</h2>" in rendered
    assert "Good grasp of chunking." in rendered
    assert "<h2>Weaknesses</h2>" in rendered
    assert "None noted." in rendered  # weaknesses section is empty here
    assert "<h2>Topics to Revisit</h2>" in rendered
    assert "<h2>Question-by-Question</h2>" in rendered
    assert "<table" in rendered
    # No <html>/<head>/<body> wrapper -- meant to be embedded in an
    # existing page (report.py's render_html() docstring).
    assert "<html" not in rendered.lower()


def test_render_html_wraps_meta_and_content_for_a_two_column_layout():
    # Regression test: session metadata and the actual report body must
    # sit in separate wrapper elements (<aside class="report-meta-rail">
    # / <div class="report-content">), not as flat <article> siblings --
    # viva room's CSS lays these out as independent-height grid columns
    # (docs/system-design/15-phase-10-web-ui-design.md's redesign
    # write-up), and plain CSS Grid auto-placement on a flat sibling
    # list would lock every row's height to the tallest item across
    # both columns, stretching the short metadata block to match
    # whatever the longest strengths/weaknesses section happens to be.
    session = _session()
    qa_records = [_qa("q1", "rag", "answered", _record("correct", did_well=["Good grasp of chunking."]))]
    report = ReportBuilder().build(session, qa_records)

    rendered = render_html(report)

    meta_start = rendered.index('<aside class="report-meta-rail">')
    meta_end = rendered.index("</aside>")
    content_start = rendered.index('<div class="report-content">')
    content_end = rendered.rindex("</div>")

    assert meta_start < meta_end < content_start < content_end
    meta_html = rendered[meta_start:meta_end]
    content_html = rendered[content_start:content_end]
    assert 'class="report-meta"' in meta_html
    assert "<h2>Strengths</h2>" not in meta_html
    assert "<h2>Strengths</h2>" in content_html
    assert 'class="report-meta"' not in content_html


def test_render_html_escapes_llm_derived_text():
    # Regression test: every string in a Report can originate from LLM
    # output grounded in the analyzed repo's own content -- a repo
    # crafted to prompt-inject HTML/script into an LLM's answer must not
    # be able to run script in whoever's browser views the report.
    session = _session()
    qa_records = [
        _qa(
            "q1", "rag", "answered",
            _record(
                "correct",
                summary='<script>alert(1)</script>',
                did_well=['<img src=x onerror="alert(2)">'],
            ),
            question_text='<script>alert(3)</script>',
        )
    ]
    report = ReportBuilder().build(session, qa_records)

    rendered = render_html(report)

    assert "<script>" not in rendered
    assert "<img" not in rendered  # only the escaped &lt;img...&gt; form should appear
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "&lt;img src=x onerror=" in rendered


def test_render_html_marks_needs_review_rows():
    session = _session()
    qa_records = [_qa("q1", "rag", "answered", None)]  # -> needs_review, per ReportBuilder.build
    report = ReportBuilder().build(session, qa_records)

    rendered = render_html(report)

    assert 'class="needs-review"' in rendered
    assert "needs review" in rendered


# docs/system-design/28-phase-23-validation-followups-design.md §28.2: a
# model returned "None. ..." as a weakness and the report rolled it up.


def _weakness_report(point: str, cited_file: str | None = "src/module.py"):
    session = _session()
    record = _record(
        "incorrect",
        missed=[MissedPoint(point=point, cited_file=cited_file)],
    )
    return ReportBuilder().build(
        session, [_qa("q1", "architecture", "answered", record)]
    )


@pytest.mark.parametrize(
    "point",
    [
        "None.",
        "None",
        "N/A",
        "Nil.",
        "Nothing.",
        "None. The specific grants listed are correctly identified.",
        "None noted",
        "None identified.",
        "Nothing found",
        "None to report",
        "No weaknesses identified.",
        "No significant issues were found.",
        "  none.  ",
    ],
)
def test_non_finding_weakness_is_dropped(point):
    report = _weakness_report(point)

    assert report.weaknesses == []
    assert "_None noted._" in render_markdown(report)


@pytest.mark.parametrize(
    "point",
    [
        "None of the error paths are tested.",
        "Nothing in the answer explains the retry limit.",
        "No mention of the fallback branch.",
        "The loop bound was misread.",
    ],
)
def test_real_weakness_is_kept(point):
    report = _weakness_report(point)

    assert report.weaknesses == [f"{point} (src/module.py)"]


def test_non_finding_strength_is_dropped_and_real_ones_kept():
    session = _session()
    record = _record(
        "correct", did_well=["None.", "Explained the state machine well."]
    )

    report = ReportBuilder().build(
        session, [_qa("q1", "architecture", "answered", record)]
    )

    assert report.strengths == ["Explained the state machine well."]


def test_weakness_with_an_na_style_citation_is_shown_without_a_citation():
    """Phase 26 (docs/system-design/31-phase-26-followups-design.md §31.5):
    a point stored with `cited_file="N/A (Not present in the policy file)"`
    must not render as a citation."""
    session = _session()
    qa_records = [
        _qa(
            "q1", "rag", "answered",
            _record(
                "partial",
                missed=[MissedPoint(point="Did not mention retries.", cited_file="N/A (Not present in the policy file)")],
                did_wrong=[MissedPoint(point="Said it was synchronous.", cited_file="src/viva/evaluator.py:42")],
            ),
        ),
    ]

    report = ReportBuilder().build(session, qa_records)

    assert "Did not mention retries." in report.weaknesses
    assert all("N/A" not in w for w in report.weaknesses)
    assert "Said it was synchronous. (src/viva/evaluator.py:42)" in report.weaknesses


# -- Phase 27: report points (docs/system-design/32-phase-27-duplicate-
# questions-design.md §32.6) ------------------------------------------------

def test_a_citation_the_point_already_contains_is_not_appended_again():
    path = "throttle4j-spring/src/main/java/Throttle4jProperties.java:9-70"
    session = _session()
    qa_records = [
        _qa("q1", "rag", "answered", _record(
            "incorrect",
            did_wrong=[MissedPoint(point=f"The answer invents fields, but the code in `{path}` only has `enabled`.", cited_file=path)],
        )),
    ]

    report = ReportBuilder().build(session, qa_records)

    assert len(report.weaknesses) == 1
    assert report.weaknesses[0].count("Throttle4jProperties.java") == 1


def test_a_citation_is_still_appended_when_the_point_does_not_contain_it():
    session = _session()
    qa_records = [
        _qa("q1", "rag", "answered", _record(
            "partial", missed=[MissedPoint(point="Did not mention retries.", cited_file="src/retry.py:12-30")],
        )),
    ]

    report = ReportBuilder().build(session, qa_records)

    assert report.weaknesses == ["Did not mention retries. (src/retry.py:12-30)"]


def test_a_point_cut_at_the_schema_cap_is_shown_with_an_ellipsis():
    cut = "x" * 299 + "T"  # exactly MAX_POINT_LENGTH, ends mid-word
    session = _session()
    qa_records = [
        _qa("q1", "rag", "answered", _record("partial", missed=[MissedPoint(point=cut, cited_file="a.py:1")])),
    ]

    report = ReportBuilder().build(session, qa_records)

    assert report.weaknesses[0].startswith(cut + "\u2026")


def test_a_point_under_the_cap_gets_no_ellipsis():
    session = _session()
    qa_records = [
        _qa("q1", "rag", "answered", _record("partial", missed=[MissedPoint(point="Short point.", cited_file="a.py:1")])),
    ]

    assert ReportBuilder().build(session, qa_records).weaknesses == ["Short point. (a.py:1)"]


# -- Phase 28: report assembly (docs/system-design/33-phase-28-log-and-
# report-fixes-design.md §33.3) -------------------------------------------------

def _wrong(question_id: str, *points: str):
    return _qa(question_id, "rag", "answered", _record(
        "incorrect", missed=[MissedPoint(point=p, cited_file="a.py:1") for p in points],
    ))


def _right(question_id: str, *points: str):
    return _qa(question_id, "rag", "answered", _record("correct", did_well=list(points)))


def test_weaknesses_are_taken_across_questions_not_from_the_first_few():
    qa_records = [
        _wrong("q1", "q1 first", "q1 second", "q1 third", "q1 fourth"),
        _wrong("q2", "q2 first"),
        _wrong("q3", "q3 first"),
        _wrong("q4", "q4 first"),
    ]

    report = ReportBuilder().build(_session(), qa_records, max_items_per_section=4)

    assert [w.split(" (")[0] for w in report.weaknesses] == [
        "q1 first", "q2 first", "q3 first", "q4 first",
    ]


def test_after_every_question_has_one_the_second_findings_follow_in_question_order():
    qa_records = [
        _wrong("q1", "q1 first", "q1 second", "q1 third"),
        _wrong("q2", "q2 first", "q2 second"),
        _wrong("q3", "q3 first"),
    ]

    report = ReportBuilder().build(_session(), qa_records, max_items_per_section=10)

    assert [w.split(" (")[0] for w in report.weaknesses] == [
        "q1 first", "q2 first", "q3 first", "q1 second", "q2 second", "q1 third",
    ]


def test_strengths_are_spread_across_questions_too():
    qa_records = [
        _right("q1", "q1 a", "q1 b", "q1 c"),
        _right("q2", "q2 a"),
    ]

    report = ReportBuilder().build(_session(), qa_records, max_items_per_section=2)

    assert report.strengths == ["q1 a", "q2 a"]


def test_a_duplicate_finding_does_not_take_a_slot_from_a_later_question():
    qa_records = [
        _right("q1", "Understood the retry loop."),
        _right("q2", "understood the retry loop."),
        _right("q3", "Knew the default timeout."),
    ]

    report = ReportBuilder().build(_session(), qa_records, max_items_per_section=2)

    assert report.strengths == ["Understood the retry loop.", "Knew the default timeout."]


@pytest.mark.parametrize("bare", ["simple.c:3-5", "simple.c", "src/viva/report.py:10", "Calculator.java:12", "a\\b\\c.py:1-9"])
def test_a_finding_that_is_only_a_citation_is_dropped(bare):
    qa_records = [_right("q1", bare, "Correctly identified the formula n * (n + 1) / 2.")]

    report = ReportBuilder().build(_session(), qa_records)

    assert report.strengths == ["Correctly identified the formula n * (n + 1) / 2."]


def test_a_sentence_that_merely_mentions_a_file_is_kept():
    qa_records = [_right("q1", "Correctly stated the O(1) result for simple.c:3-5.")]

    assert ReportBuilder().build(_session(), qa_records).strengths == [
        "Correctly stated the O(1) result for simple.c:3-5."
    ]


def test_skipped_duplicates_are_not_counted_as_questions():
    qa_records = [
        _right("q1", "a"),
        _right("q2", "b"),
        _qa("q3", "rag", "skipped_duplicate_question", None),
        _qa("q4", "rag", "skipped_duplicate_question", None),
        _qa("q5", "rag", "pending", None),
    ]

    report = ReportBuilder().build(_session(), qa_records)

    assert report.answered_count == 2
    assert report.total_questions == 3  # 2 answered + 1 never reached
    assert any("2 questions skipped (duplicate of an earlier question)" in n for n in report.coverage_notes)
    assert "- **Answered:** 2/3" in render_markdown(report)


# -- Phase 29: non-answers in the report (docs/system-design/34-phase-29-
# skipped-text-and-non-answer-report-design.md §34.3) ---------------------------

def _not_attempted(question_id: str, category: str):
    return _qa(question_id, category, "answered", _record("not_attempted", summary="No substantive answer was given."))


def test_a_non_answer_makes_its_category_a_topic_to_revisit():
    qa_records = [_right("q1", "Knew the formula."), _not_attempted("q2", "implementation_detail")]

    report = ReportBuilder().build(_session(), qa_records)

    assert report.topics_to_revisit == ["implementation_detail"]


def test_a_non_answer_adds_no_weakness_text():
    qa_records = [_not_attempted("q1", "architecture")]

    report = ReportBuilder().build(_session(), qa_records)

    assert report.weaknesses == []
    assert report.strengths == []


def test_a_category_is_listed_once_and_ordered_by_how_often_it_was_missed():
    qa_records = [
        _not_attempted("q1", "architecture"),
        _qa("q2", "error_handling", "answered", _record("incorrect", missed=[MissedPoint(point="p", cited_file="a.py:1")])),
        _qa("q3", "error_handling", "answered", _record("partial", missed=[MissedPoint(point="p2", cited_file="a.py:1")])),
        _not_attempted("q4", "architecture"),
        _not_attempted("q5", "architecture"),
    ]

    report = ReportBuilder().build(_session(), qa_records)

    assert report.topics_to_revisit == ["architecture", "error_handling"]


def test_the_header_counts_non_answers_in_markdown_and_html_only_when_there_are_some():
    with_gaps = ReportBuilder().build(_session(), [_right("q1", "a"), _not_attempted("q2", "architecture"), _not_attempted("q3", "architecture")])
    without = ReportBuilder().build(_session(), [_right("q1", "a")])

    assert "- **Not attempted:** 2" in render_markdown(with_gaps)
    assert "<dt>Not attempted</dt><dd>2</dd>" in render_html(with_gaps)
    assert "Not attempted" not in render_markdown(without)
    assert "Not attempted" not in render_html(without)


def test_a_correct_answer_alone_still_has_no_topics():
    assert ReportBuilder().build(_session(), [_right("q1", "a")]).topics_to_revisit == []

# -- report download names ---------------------------------------------------

from viva.report import report_filename  # noqa: E402


def test_report_filename_has_the_repo_and_the_session_id():
    assert report_filename("Dhruv0306/throttle4j", "f59980e060aa", "md") == (
        "report-Dhruv0306-throttle4j_session_f59980e060aa.md"
    )
    assert report_filename("Dhruv0306/viva-cli-test-c", "150aadf6f745", "json") == (
        "report-Dhruv0306-viva-cli-test-c_session_150aadf6f745.json"
    )


def test_two_sessions_on_one_repo_get_different_names():
    assert report_filename("o/r", "aaa111", "md") != report_filename("o/r", "bbb222", "md")


def test_a_session_without_a_repo_slug_is_still_named():
    assert report_filename(None, "abc123", "md") == "report_session_abc123.md"
    assert report_filename("", "abc123", "json") == "report_session_abc123.json"


@pytest.mark.parametrize(
    "slug",
    ['o/r"; evil="x', "o/r\r\nSet-Cookie: x=y", "o/r name", "../../etc/passwd"],
)
def test_report_filename_cannot_break_out_of_a_header_or_a_path(slug):
    name = report_filename(slug, "abc123", "md")

    assert all(c.isalnum() or c in "._-" for c in name)
    assert "/" not in name and "\\" not in name and '"' not in name


def test_a_hostile_session_id_is_sanitized_too():
    name = report_filename("o/r", 'abc"\n123', "md")

    assert '"' not in name and "\n" not in name


# -- Phase 32: analysis notes (grammar download fallback) -------------------

_GRAMMAR_NOTE = (
    "14 file(s) used line-window extraction because the tree-sitter grammar "
    "for java could not be downloaded"
)


def _build(**kwargs):
    return ReportBuilder().build(_session(), [], **kwargs)


def test_analysis_notes_default_to_empty():
    report = _build()
    assert report.analysis_notes == []
    assert json.loads(render_json(report))["analysis_notes"] == []


def test_builder_carries_analysis_notes_into_json():
    report = _build(analysis_notes=[_GRAMMAR_NOTE])
    assert json.loads(render_json(report))["analysis_notes"] == [_GRAMMAR_NOTE]


def test_markdown_shows_analysis_note_under_the_header():
    text = render_markdown(_build(analysis_notes=[_GRAMMAR_NOTE]))
    assert f"- **Analysis:** {_GRAMMAR_NOTE}" in text
    # In the header block, before the first section.
    assert text.index("**Analysis:**") < text.index("## Strengths")


def test_markdown_has_no_analysis_line_without_notes():
    assert "**Analysis:**" not in render_markdown(_build())


def test_html_shows_and_escapes_analysis_note():
    html_text = render_html(_build(analysis_notes=["a <b>bold</b> claim"]))
    assert "<dt>Analysis</dt><dd>a &lt;b&gt;bold&lt;/b&gt; claim</dd>" in html_text


def test_html_has_no_analysis_row_without_notes():
    assert "<dt>Analysis</dt>" not in render_html(_build())


def _write_profile(tmp_path, stats: dict) -> str:
    path = tmp_path / "profile.json"
    path.write_text(json.dumps({"repo_slug": "o/r", "analysis_stats": stats}), encoding="utf-8")
    return str(path)


def test_loader_reads_the_grammar_note_from_the_saved_profile(tmp_path):
    path = _write_profile(
        tmp_path,
        {"files_analyzed": 20, "ast_parsed": 6, "line_window_fallback": 14,
         "parse_failures_by_language": {}, "grammar_unavailable_by_language": {"java": 14}},
    )
    assert load_analysis_notes(_session(profile_path=path)) == [_GRAMMAR_NOTE]


def test_loader_gives_no_note_when_nothing_fell_back_for_a_grammar(tmp_path):
    path = _write_profile(
        tmp_path,
        {"files_analyzed": 20, "ast_parsed": 20, "line_window_fallback": 0,
         "parse_failures_by_language": {}, "grammar_unavailable_by_language": {}},
    )
    assert load_analysis_notes(_session(profile_path=path)) == []


def test_loader_accepts_a_profile_saved_before_the_field_existed(tmp_path):
    path = _write_profile(
        tmp_path,
        {"files_analyzed": 5, "ast_parsed": 5, "line_window_fallback": 0, "parse_failures_by_language": {}},
    )
    assert load_analysis_notes(_session(profile_path=path)) == []


@pytest.mark.parametrize("make_path", ["none", "missing", "corrupt", "no_stats", "wrong_shape"])
def test_loader_never_fails_when_the_profile_is_unusable(tmp_path, make_path):
    # The report is a read of persisted state: a profile removed by retention
    # cleanup or damaged on disk must cost the note, never the report.
    if make_path == "none":
        profile_path = None
    elif make_path == "missing":
        profile_path = str(tmp_path / "gone.json")
    else:
        file = tmp_path / "p.json"
        file.write_text(
            {"corrupt": "{not json", "no_stats": "{}", "wrong_shape": '{"analysis_stats": [1, 2]}'}[make_path],
            encoding="utf-8",
        )
        profile_path = str(file)
    assert load_analysis_notes(_session(profile_path=profile_path)) == []


def test_markdown_keeps_coverage_notes_directly_under_the_answered_line():
    # The indented coverage notes belong to the Answered (or Not attempted)
    # line. An Analysis line placed before them would adopt them as children.
    report = dataclasses.replace(
        _build(analysis_notes=[_GRAMMAR_NOTE]),
        coverage_notes=["6 questions planned but not reached before the session ended."],
    )
    lines = render_markdown(report).splitlines()

    answered = next(i for i, line in enumerate(lines) if line.startswith("- **Answered:**"))
    assert lines[answered + 1] == "  - 6 questions planned but not reached before the session ended."
    assert lines[answered + 2] == f"- **Analysis:** {_GRAMMAR_NOTE}"
