"""The Orchestrator (docs/plan.md Phase 6, docs/design.md §1/§2).

The first place multiple components get called by one caller, per
design.md's component rule ("no service calls another directly --
mediated by the Orchestrator"): Ingest -> Analyzer -> Indexer -> QuestionGen
in sequence for `start`/`resume`, driving the session state machine
(design.md §2) and persisting every transition through `SessionStore`
(docs/system-design/11-phase-6-session-loop-design.md).

Public entrypoints: `Orchestrator.start()` and `Orchestrator.resume()`.
`cli.py`'s `start`/`resume`/`list` commands are thin wrappers around this
class plus a `SessionUI` (see `session_ui.py`).
"""
from __future__ import annotations

import dataclasses
import logging
import time
import math
import uuid
from pathlib import Path

from viva.analyzer import analyze_repo
from viva.classification import ClassificationProvider
from viva.config import Config
from viva.embedding_client import EmbeddingClient, OllamaEmbeddingClient
from viva.evaluator import Evaluator
from viva.indexer import index_repo
from viva.indexer.store import VectorStore
from viva.ingest import ingest_repo
from viva.ingest.clone import CloneError, validate_repo_url
from viva.llm_client import LLMClient, OllamaClient
from viva.planning import compute_replenished_plan, rank_pending_items
from viva.session_logging import TRACEBACK_FILE_ONLY, session_log_context
from viva.similarity import find_lexical_duplicate
from viva.profile import ProjectProfile
from viva.questiongen import build_coverage_plan, generate_question
from viva.questiongen.models import QuestionPlanItem
from viva.session_ui import SessionSummary, SessionUI
from viva.storage import QARecordRow, SessionStore
from viva.storage.session_store import (
    ANSWERED,
    ASKED,
    EVAL_CLASSIFIED,
    EVAL_FEEDBACK_PENDING,
    SKIPPED_DUPLICATE_QUESTION,
    SKIPPED_DUPLICATE_TARGET,
    SKIPPED_NO_GROUNDING,
    SKIPPED_TIME_COLLAPSE,
)
from viva.timer import AnswerTimer

logger = logging.getLogger(__name__)

# Phase 30 (docs/system-design/35-phase-30-session-logs-and-duplicate-logging-
# design.md §35.3): the detail of every duplicate decision. A separate logger
# so it can be file-only (see viva.cli._NOISY_LOGGER_NAMES): one line per
# rejected candidate and per judge call would drown the live terminal.
duplicates_logger = logging.getLogger("viva.duplicates")

# Terminal states that make a session's `IN_PROGRESS` loop stop asking new
# questions (design.md §2).
_LOOP_EXIT_STATUSES = {"TIME_EXPIRED", "QUESTIONS_EXHAUSTED"}

# Statuses before IN_PROGRESS that Phase 6 doesn't attempt to resume into --
# see docs/system-design/11-phase-6-session-loop-design.md "Known
# limitations / deliberate scope-narrowing" for why. Public (no leading
# underscore) since Phase 10's web UI needs the same set to decide
# whether to offer a "Resume" button at all -- see is_resumable() below.
NOT_RESUMABLE_PRE_SESSION_STATUSES = {"INGESTING", "ANALYZING", "INDEXING", "PLANNING"}


def is_resumable(status: str) -> bool:
    """Whether `Orchestrator.resume()` would accept a session in this
    status, without actually calling it. Single source of truth for
    "can this session be resumed" so callers that only need a yes/no
    answer -- e.g. the web UI deciding whether to show a Resume button
    (docs/system-design/15-phase-10-web-ui-design.md) -- don't have to
    duplicate `resume()`'s own status checks and risk drifting out of
    sync with them if the state machine changes. `resume()` itself keeps
    its own explicit branching below (COMPLETE vs. FAILED vs. pre-session
    each need a different error message), it doesn't call this."""
    return status not in ({"COMPLETE", "FAILED"} | NOT_RESUMABLE_PRE_SESSION_STATUSES)


# Bounded number of ranked candidates tried per round before accepting
# whichever came closest (see _run_live_session) -- keeps the worst-case
# extra LLM/embedding cost (all excluded from the user's clock) small
# rather than unbounded on a repo where duplication is pervasive.
_MAX_DEDUP_CANDIDATES = 3

# Phase 27 (docs/system-design/32-phase-27-duplicate-questions-design.md
# §32.3). Once this many questions have really been asked, a round in
# which every candidate is a duplicate skips them instead of asking one
# anyway. Before it, asking the duplicate stays the rule: a similarity
# threshold that is too eager must never leave a session with a couple of
# questions (the lesson of §11.9).
_MIN_QUESTIONS_BEFORE_SKIPPING_DUPLICATES = 3

# Phase 28 (docs/system-design/33-phase-28-log-and-report-fixes-design.md
# §33.4). A candidate whose nearest asked question has embedding similarity
# in [_PARAPHRASE_CHECK_FLOOR, QUESTION_SIMILARITY_THRESHOLD) is too close to
# call by score: on a real session, reworded duplicates scored 0.80 to 0.88
# while the best pair of different questions scored 0.887. A model decides.
# Below the floor the pair is different enough not to ask.
_PARAPHRASE_CHECK_FLOOR = 0.80


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def _brief(text: str, limit: int = 160) -> str:
    """One line of a question for a log: whitespace collapsed, cut at `limit`."""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


class OrchestratorError(RuntimeError):
    """Base for errors the CLI translates into a specific exit code."""


class SessionNotFoundError(OrchestratorError):
    pass


class SessionAlreadyCompleteError(OrchestratorError):
    pass


class SessionNotResumableError(OrchestratorError):
    """Raised for a session that crashed before reaching `IN_PROGRESS` --
    see `NOT_RESUMABLE_PRE_SESSION_STATUSES`."""


class InvalidParametersError(OrchestratorError):
    """Raised when a caller-supplied session parameter is malformed --
    e.g. a non-positive `duration_minutes` (docs/system-design/
    19-panel-review-findings-2026-09.md §19.3.1). Distinct from a
    generic `OrchestratorError` the same way `SessionNotFoundError`/
    `SessionAlreadyCompleteError`/`SessionNotResumableError` already are,
    so both `cli.py` and `web/app.py` can map "the caller passed a bad
    value" to a specific exit code / HTTP status ahead of their
    respective catch-alls, rather than the generic "unexpected failure"
    code path."""


class Orchestrator:
    def __init__(
        self,
        config: Config,
        session_store: SessionStore,
        ui: SessionUI,
        llm_client: LLMClient | None = None,
        embedding_client: EmbeddingClient | None = None,
        vector_store: VectorStore | None = None,
        classification_provider: ClassificationProvider | None = None,
    ) -> None:
        self.config = config
        self.store = session_store
        self.ui = ui
        self.llm_client = llm_client or OllamaClient(
            model=config.llm_model, temperature=config.temperature, host=config.ollama_host
        )
        self.embedding_client = embedding_client or OllamaEmbeddingClient(
            model=config.embedding_model, host=config.ollama_host
        )
        self.vector_store = vector_store or VectorStore(config.vector_db_path)
        self.classification_provider = classification_provider or Evaluator(
            self.store, self.vector_store, self.llm_client
        )
        # FR15's third dedup layer (see _is_semantic_duplicate). Keyed by
        # question_id; session-scoped, since a fresh Orchestrator is
        # constructed per CLI invocation (start() or resume()).
        self._question_embeddings: dict[str, list[float]] = {}

    # -- viva start ----------------------------------------------------------

    def start(
        self,
        repo_url: str,
        branch: str | None = None,
        duration_minutes: int | None = None,
        session_name: str | None = None,
    ) -> str:
        # Validate before any side effect (session-id generation, the row
        # write below) -- see docs/system-design/20-phase-14-security-
        # hardening-design.md §20.1.3/§20.2. validate_repo_url()'s return
        # value is discarded here; it exists purely to raise CloneError
        # early for a malformed repo_url so no session row gets persisted
        # for a request that should never have been accepted. The real
        # slug is derived again, cheaply, inside clone_repo() moments
        # later -- not worth threading through as a parameter just to
        # avoid recomputing a regex match.
        validate_repo_url(repo_url)
        if duration_minutes is not None and duration_minutes <= 0:
            raise InvalidParametersError(
                f"duration_minutes must be positive, got {duration_minutes}."
            )

        session_id = uuid.uuid4().hex[:12]
        effective_duration_minutes = (
            duration_minutes if duration_minutes is not None
            else self.config.viva_duration_minutes
        )
        duration_seconds = float(effective_duration_minutes * 60)

        # Row created (status=INGESTING) and session_id handed to the UI
        # before cloning starts, so it's captured even if this crashes --
        # CLI contract §6.1's "prints session_id immediately."
        self.store.create_session(
            session_id, repo_url=repo_url, branch=branch,
            session_name=session_name, duration_seconds=duration_seconds,
        )
        started_at = time.monotonic()
        self.ui.session_started(session_id)

        # Phase 30 (docs/system-design/35-phase-30-session-logs-and-duplicate-
        # logging-design.md §35.2): everything logged from here belongs to
        # this session's own log file.
        with session_log_context(session_id, release=True):
            try:
                profile, collection_name = self._run_setup_pipeline(
                    session_id, repo_url, branch
                )
                self._run_planning(session_id, profile, effective_duration_minutes)
            except Exception as exc:
                # Phase 37 (docs/system-design/42-phase-37-ollama-host-
                # diagnosis-design.md §42.10): this used to store and print
                # str(exc) and nothing else, so a failed session left only
                # the text "timed out" -- no exception type, no stage, no
                # elapsed time. The status still names the stage here,
                # because set_failed() below is what overwrites it.
                stage = self._setup_stage(session_id)
                logger.exception(
                    "Session %s setup failed during %s after %.1fs",
                    session_id, stage, time.monotonic() - started_at,
                    extra={TRACEBACK_FILE_ONLY: True},
                )
                self.store.set_failed(session_id, f"{exc} (during {stage})")
                self.ui.error(f"Session setup failed during {stage}: {exc}")
                raise

            self._run_live_session(session_id, profile, collection_name, duration_seconds,
                                    initial_elapsed_seconds=0.0)
        return session_id

    _SETUP_STAGE_WORDS = {
        "INGESTING": "cloning and sampling",
        "ANALYZING": "analysis",
        "INDEXING": "indexing",
        "PLANNING": "planning",
    }

    def _setup_stage(self, session_id: str) -> str:
        """The stage a setup failure happened in, from the status the
        pipeline set on entering it."""
        record = self.store.get_session(session_id)
        status = record.status if record is not None else ""
        return self._SETUP_STAGE_WORDS.get(status, "setup")

    def _run_setup_pipeline(
        self, session_id: str, repo_url: str, branch: str | None
    ) -> tuple[ProjectProfile, str]:
        self.ui.stage_started("Cloning and sampling repo")
        try:
            ingest_result = ingest_repo(repo_url, self.config, branch=branch)
        except CloneError as exc:
            raise OrchestratorError(f"Clone failed: {exc}") from exc
        self.ui.stage_completed(
            "Ingest",
            f"{ingest_result.files_analyzed}/{ingest_result.files_total} files sampled",
        )

        self.store.update_status(session_id, "ANALYZING")
        self.ui.stage_started("Analyzing codebase")
        analysis_result = analyze_repo(
            ingest_result, self.config, self.llm_client, on_progress=self._report_analysis_progress
        )
        analysis_detail = f"{len(analysis_result.modules)} module(s) summarized"
        grammar_note = analysis_result.analysis_stats.grammar_note()
        if grammar_note:
            # Phase 32: a download failure changed how files were read; say so
            # on the stage line the CLI and the web UI both show.
            analysis_detail += f"; {grammar_note}"
        self.ui.stage_completed("Analysis", analysis_detail)

        profile = ProjectProfile.build(ingest_result, analysis_result)

        self.store.update_status(session_id, "INDEXING")
        self.ui.stage_started("Indexing for retrieval")
        index_result = index_repo(profile, self.config, self.embedding_client, self.vector_store)
        if index_result.stats.reused_existing_collection:
            detail = "reusing existing index for this commit -- no re-embedding needed"
        else:
            detail = f"{index_result.stats.chunks_built} chunk(s) indexed"
        self.ui.stage_completed("Indexing", detail)

        profile_path = self._profile_path(session_id)
        profile.save(profile_path)
        self.store.set_pipeline_artifacts(
            session_id,
            repo_slug=profile.repo_slug,
            commit_sha=profile.commit_sha,
            collection_name=index_result.collection_name,
            profile_path=str(profile_path),
        )
        return profile, index_result.collection_name

    def _run_planning(
        self, session_id: str, profile: ProjectProfile, duration_minutes: int
    ) -> list[QuestionPlanItem]:
        """Builds the initial coverage plan (FR12) and persists it.

        `duration_minutes` is the *effective* duration for this specific
        session (the caller's explicit choice, or `self.config
        .viva_duration_minutes` when none was given -- see `start()`),
        not necessarily the same as `self.config.viva_duration_minutes`
        itself. Found via a real session (docs/system-design/
        18-phase-13-architecture-tier-questions-design.md §18.7): a
        5-minute session picked in the web UI still produced a 9-question
        plan, because `self.config.max_questions` had already been fixed
        at process-startup time from the `.env` file's global
        `VIVA_DURATION_MINUTES`, and `build_coverage_plan(profile,
        self.config)` had no way to know this particular session asked
        for something shorter. `duration_minutes` here is what closes
        that gap -- when `MAX_QUESTIONS` wasn't pinned explicitly, the
        budget used for *this* plan is rederived from *this* session's
        actual duration, not the process-wide default.
        """
        self.store.update_status(session_id, "PLANNING")
        self.ui.stage_started("Planning question coverage")
        planning_config = self.config
        if not self.config.max_questions_explicit:
            planning_config = dataclasses.replace(
                self.config, max_questions=max(1, duration_minutes // 2)
            )
        # Phase 13 follow-up (docs/system-design/18-phase-13-architecture-
        # tier-questions-design.md §18.8): logged at INFO rather than
        # DEBUG specifically because "why did my plan come out this size"
        # turned out to be genuinely hard to diagnose from the outside --
        # two real sessions produced a confusing question count before
        # this line existed, and there was no way to tell from the
        # outside whether duration_minutes, max_questions_explicit, or
        # the resulting budget were what the person expected without
        # instrumenting the process by hand.
        logger.info(
            "Planning session %s: duration_minutes=%s max_questions_explicit=%s "
            "-> max_questions=%s",
            session_id, duration_minutes, self.config.max_questions_explicit,
            planning_config.max_questions,
        )
        plan = build_coverage_plan(profile, planning_config)
        self.store.save_plan(session_id, plan)
        self.ui.stage_completed("Planning", f"{len(plan)} question(s) planned")
        return plan

    def _profile_path(self, session_id: str) -> Path:
        return Path(self.config.session_db_path).parent / f"{session_id}-profile.json"

    # -- viva resume -----------------------------------------------------------

    def resume(self, session_id: str) -> None:
        with session_log_context(session_id, release=True):
            self._resume(session_id)

    def _resume(self, session_id: str) -> None:
        record = self.store.get_session(session_id)
        if record is None:
            raise SessionNotFoundError(f"No session found with id {session_id!r}.")
        if record.status == "COMPLETE":
            raise SessionAlreadyCompleteError(
                f"Session {session_id} is already complete. Use `viva report {session_id}` instead."
            )
        if record.status == "FAILED":
            raise SessionNotResumableError(
                f"Session {session_id} failed before completing setup: {record.error_message}. "
                "Start a new session instead."
            )
        if record.status in NOT_RESUMABLE_PRE_SESSION_STATUSES:
            raise SessionNotResumableError(
                f"Session {session_id} was interrupted during {record.status} pipeline setup, "
                "before the live Q&A session began, and can't be resumed in-place -- "
                "start a new session instead."
            )

        self.ui.session_started(session_id)
        self.ui.stage_started("Reloading persisted session state")
        profile = ProjectProfile.load(record.profile_path)

        # NFR3: a crash between record_question_asked() and record_answer()
        # (process dies while a question is on screen) leaves that item
        # stuck at status='asked' forever -- pending-only lookups never
        # revisit it, silently dropping a question the person never
        # actually got to answer. Requeue it as pending before resuming the
        # loop so it's re-presented (its question_text/grounding_chunk_ids
        # are preserved, so this doesn't cost another LLM generation call).
        requeued = self.store.requeue_orphaned_asked_items(session_id)
        detail = f"resuming at {record.status}"
        if requeued:
            detail += f" ({requeued} previously-asked, unanswered question requeued)"
        self.ui.stage_completed("Reload", detail)

        elapsed_seconds = self._elapsed_answer_seconds(session_id)
        # Phase 31 §36.3: a resumed session was invisible in its own log. This
        # is the first line after the interruption, so the file shows where
        # the two runs join and what state the second one started from.
        logger.info(
            "Resuming session %s from status %s: %d question(s) answered, %d pending, "
            "%.0f of %d answer-seconds used%s",
            session_id,
            record.status,
            self._answered_count(session_id),
            len(self.store.get_pending_plan_items(session_id)),
            elapsed_seconds,
            record.duration_seconds,
            f", {requeued} unanswered question(s) requeued" if requeued else "",
        )
        self._run_live_session(
            session_id, profile, record.collection_name,
            duration_seconds=record.duration_seconds,
            initial_elapsed_seconds=elapsed_seconds,
        )

    def _elapsed_answer_seconds(self, session_id: str) -> float:
        """Best-effort reconstruction of time already spent answering, from
        persisted `asked_at`/`answered_at` timestamps -- see
        docs/system-design/11-phase-6-session-loop-design.md for why this is
        approximate (it can't recover time spent mid-answer when the
        process was interrupted, only completed question/answer pairs)."""
        import datetime as _dt

        total = 0.0
        for record in self.store.get_qa_records(session_id):
            if record.status == ANSWERED and record.asked_at and record.answered_at:
                asked = _dt.datetime.fromisoformat(record.asked_at)
                answered = _dt.datetime.fromisoformat(record.answered_at)
                total += (answered - asked).total_seconds()
        return total

    # -- the live Q&A loop (IN_PROGRESS) ----------------------------------------

    def _run_live_session(
        self,
        session_id: str,
        profile: ProjectProfile,
        collection_name: str,
        duration_seconds: float,
        initial_elapsed_seconds: float,
    ) -> None:
        self.store.update_status(session_id, "IN_PROGRESS")
        self.classification_provider.bind_session(session_id, collection_name)
        # §12.6: re-enqueues anything a crashed prior process left
        # mid-evaluation. A no-op on a fresh start() (nothing classified/
        # feedback_pending yet) -- only resume() ever has something here,
        # but calling it unconditionally avoids a resume-only special case.
        self.classification_provider.requeue_unfinished()
        timer = AnswerTimer(duration_seconds)
        timer.start(initial_elapsed_seconds=initial_elapsed_seconds)
        with timer.excluding():
            self._seed_embedding_cache(session_id)

        question_number = self._already_asked_count(session_id)
        while True:
            if timer.expired():
                self.store.update_status(session_id, "TIME_EXPIRED")
                break

            pending = self.store.get_pending_plan_items(session_id)
            if not pending:
                # Phase 13 (docs/system-design/18-phase-13-architecture-
                # tier-questions-design.md §18.5): the timer hasn't
                # expired (checked at the top of this iteration) but the
                # plan is drained -- try to extend it before declaring
                # the session over, rather than ending early with real
                # time still on the clock.
                if self._replenish_plan(session_id, profile):
                    continue
                self.store.update_status(session_id, "QUESTIONS_EXHAUSTED")
                break

            ranked = self._rank_pending_items(session_id, pending)
            selected_item: QARecordRow | None = None
            question_text = ""
            grounding_chunk_ids: list[str] = []
            fallback: tuple[QARecordRow, str, list[str], list[float]] | None = None
            duplicate_candidates: list[tuple[QARecordRow, str]] = []
            asked_texts = self._already_asked_question_texts(session_id)

            for candidate in ranked[:_MAX_DEDUP_CANDIDATES]:
                if candidate.question_text:
                    # Requeued orphaned item (see resume()'s
                    # requeue_orphaned_asked_items call) -- already
                    # generated and grounded before the crash; re-present
                    # it as-is, no dedup check (an intentional re-ask,
                    # not a fresh candidate that might duplicate
                    # something).
                    selected_item = candidate
                    question_text = candidate.question_text
                    grounding_chunk_ids = candidate.grounding_chunk_ids
                    break

                plan_item = QuestionPlanItem(
                    id=candidate.question_id, category=candidate.category,
                    target_module=candidate.target_module, target_file=candidate.target_file,
                    architecture_topic=candidate.architecture_topic,
                    is_followup_of=candidate.is_followup_of,
                )
                with timer.excluding():
                    generated = generate_question(
                        plan_item, profile, self.config, self.vector_store,
                        collection_name, self.embedding_client, self.llm_client,
                        avoid_questions=asked_texts,
                    )
                if generated is None:
                    self.store.mark_item_status(session_id, candidate.question_id, SKIPPED_NO_GROUNDING)
                    continue

                with timer.excluding():
                    candidate_vec = self._embed_text(generated.question_text)
                    # Two layers (Phase 27 §32.2): word overlap, which needs
                    # no model and catches a near-verbatim rephrase, then
                    # the embedding check for paraphrases.
                    duplicate_of = self._duplicate_reason(
                        session_id, generated.question_text, candidate_vec, asked_texts
                    )
                    is_duplicate = duplicate_of is not None
                    if duplicate_of is not None:
                        duplicates_logger.info(
                            "Rejected duplicate for session %s (%s): %s | matches: %s",
                            session_id,
                            duplicate_of[0],
                            _brief(generated.question_text),
                            _brief(duplicate_of[1]),
                        )

                if not is_duplicate:
                    selected_item = candidate
                    question_text = generated.question_text
                    grounding_chunk_ids = generated.grounding_chunk_ids
                    self._question_embeddings[candidate.question_id] = candidate_vec
                    break

                # Remember as a fallback -- never permanently exclude a
                # duplicate; if nothing better turns up among the bounded
                # candidates tried, ask it anyway rather than end the
                # session early (the exact lesson from the two duplicate-
                # avoidance regressions earlier in this phase -- see
                # docs/system-design/11-phase-6-session-loop-design.md
                # §11.9).
                fallback = (candidate, generated.question_text, generated.grounding_chunk_ids, candidate_vec)
                duplicate_candidates.append((candidate, generated.question_text))

            if selected_item is None:
                if fallback is None:
                    # every tried candidate was ungrounded -- nothing to
                    # ask this round; loop back and re-fetch pending
                    # (now smaller, since those got marked skipped)
                    continue
                if self._asked_count(session_id) >= _MIN_QUESTIONS_BEFORE_SKIPPING_DUPLICATES:
                    # Phase 27 §32.3: enough has been asked, and everything
                    # left this round repeats it. Skip those items (visible
                    # in the report, never silently dropped) and loop; once
                    # nothing new is left the session ends through the
                    # usual replenish / QUESTIONS_EXHAUSTED path.
                    self._skip_duplicates(session_id, duplicate_candidates)
                    continue
                selected_item, question_text, grounding_chunk_ids, fallback_vec = fallback
                self._question_embeddings[selected_item.question_id] = fallback_vec
                # Every candidate this round was a duplicate, and fewer than
                # _MIN_QUESTIONS_BEFORE_SKIPPING_DUPLICATES have been asked, so
                # the last one is asked anyway (Phase 27 §32.3). Said here so a
                # "Rejected duplicate" line followed by this question is not a
                # contradiction.
                duplicates_logger.info(
                    "Asking a duplicate anyway for session %s (fewer than %d questions asked): %s",
                    session_id,
                    _MIN_QUESTIONS_BEFORE_SKIPPING_DUPLICATES,
                    _brief(question_text),
                )

            elif duplicate_candidates and (
                self._asked_count(session_id) >= _MIN_QUESTIONS_BEFORE_SKIPPING_DUPLICATES
            ):
                # Phase 31 (docs/system-design/36-phase-31-resume-log-and-
                # early-skip-design.md §36.2): a novel question was found,
                # and the duplicates that ranked ahead of it this round are
                # skipped now instead of staying pending. Left pending, each
                # was regenerated every round, almost always with the same
                # text (13 of 39 rejections in a real session were identical
                # to a question already asked, one of them 6 times), costing
                # a model call and an embedding call each time.
                self._skip_duplicates(session_id, duplicate_candidates)

            question_number += 1
            # FR17/FR24: this UPDATE + commit() is a real disk write
            # (fsync on commit) -- overlooked when the LLM-call exclusions
            # around it were added, since it's fast enough to not matter
            # on typical local dev hardware, but it isn't LLM latency
            # that's exempt from this policy, it's bookkeeping overhead
            # that shouldn't consume the person's answering time any more
            # than an LLM call should. Real Windows CI I/O (SQLite commit
            # -fsync latency spikes are well documented there) surfaced
            # this concretely: a single unexcluded commit here was enough
            # to eat >90% of a 0.6s window in
            # test_ask_question_latency_is_excluded_from_the_answer_timer
            # on a loaded runner.
            with timer.excluding():
                self.store.record_question_asked(
                    session_id, selected_item.question_id, question_text, grounding_chunk_ids
                )
            # FR17/FR24, same reasoning as the timer.excluding() below:
            # ask_question() is a no-op-latency print in text mode, but a
            # voice-enabled SessionUI (docs/system-design/
            # 16-phase-11-voice-io-design.md §16.4) can spend several
            # real seconds synthesizing and playing the question aloud
            # here, before the person has started answering at all --
            # that's not their answering time any more than printing the
            # question text already wasn't.
            with timer.excluding():
                self.ui.ask_question(question_text, selected_item.category, question_number)
            answer_text = self.ui.read_answer(timer)
            # FR17/FR24, same reasoning as record_question_asked() above:
            # a real disk write (commit() -> fsync), not LLM latency, but
            # still not the person's answering time.
            with timer.excluding():
                self.store.record_answer(session_id, selected_item.question_id, answer_text)

            # FR17/FR24: evaluation latency must not consume the
            # person's timed session, the same as generate_question()'s
            # latency above. classify() (ClassificationProvider, e.g.
            # Evaluator) makes a real, synchronous LLM call -- without
            # this, its duration silently ate into the next question's
            # remaining time budget on every single answer (reported
            # from real use: the web UI's countdown visibly resumed
            # lower than where it had been frozen, once per question).
            with timer.excluding():
                self._maybe_queue_followup(session_id, selected_item, answer_text)

        self.store.update_status(session_id, "FINALIZING_EVALS")
        # docs/system-design/12-phase-7-evaluator-design.md §12.6: drain
        # the Evaluator's background worker, bounded so session end can't
        # hang indefinitely on one stuck model call. No-op for
        # NullClassificationProvider/any provider that doesn't override it.
        self.classification_provider.flush(self.config.eval_flush_timeout_seconds)
        self.store.update_status(session_id, "SUMMARIZING")
        self._finalize_stray_evals(session_id)
        # Report rendering itself (Phase 8) is a lazy, on-demand read by
        # `viva report`, not built here -- see docs/system-design/
        # 13-phase-8-report-design.md §13.2. SUMMARIZING's job is just the
        # integrity check above: guarantee every answered qa_record is at
        # a terminal eval_status before COMPLETE, so `viva report` and
        # FR27 can both rely on that without re-checking it themselves.
        self.store.update_status(session_id, "COMPLETE")

        self.ui.session_complete(self._build_summary(session_id))

    def _report_analysis_progress(self, step: str, done: int, total: int) -> None:
        """Forwards analyzer progress to the UI (Phase 26, docs/system-
        design/31-phase-26-followups-design.md §31.4). The analyzer wraps
        its callback, so an error here cannot fail the analysis."""
        logger.debug("Analysis progress: %s %d/%d", step, done, total)
        self.ui.stage_progress("Analyzing codebase", step, done, total)

    def _replenish_plan(self, session_id: str, profile: ProjectProfile) -> bool:
        """Called when `_run_live_session`'s pending queue is empty but
        the timer hasn't expired -- FR29. Owns the store read (current
        top-level count) and the store write (persisting the replenished
        plan); the sizing/growth decision itself is
        `planning.compute_replenished_plan()` -- see docs/system-design/
        27-phase-22-container-resumption-and-planning-split-design.md
        §27.3/§27.4 and that function's own docstring for the full
        rationale (Phase 13, §18.5)."""
        records = self.store.get_qa_records(session_id)
        current_top_level = sum(1 for r in records if r.is_followup_of is None)
        new_items = compute_replenished_plan(
            profile, self.config, current_top_level, persisted=records
        )
        if new_items is None:
            logger.info(
                "Plan replenishment found no new coverage for session %s "
                "(%d question(s) already planned)",
                session_id,
                current_top_level,
            )
            return False
        self.store.save_plan(session_id, new_items)
        logger.info(
            "Replenished plan for session %s: %d -> %d questions",
            session_id,
            current_top_level,
            current_top_level + len(new_items),
        )
        return True

    def _finalize_stray_evals(self, session_id: str) -> None:
        """Defensive SUMMARIZING pass (docs/system-design/
        13-phase-8-report-design.md §13.3): `Evaluator.flush()`'s bounded
        timeout should already leave every answered qa_record at a
        terminal eval_status (`complete`/`needs_review`), but this costs
        nothing to guard and turns COMPLETE into a hard guarantee that
        `ReportBuilder`/FR27 can rely on without re-deriving it.
        """
        for record in self.store.get_qa_records(session_id):
            if record.status == ANSWERED and record.eval_status in (
                EVAL_CLASSIFIED,
                EVAL_FEEDBACK_PENDING,
            ):
                self.store.mark_eval_needs_review(session_id, record.question_id)

    def _already_asked_count(self, session_id: str) -> int:
        return sum(
            1 for r in self.store.get_qa_records(session_id) if r.status in (ASKED, ANSWERED)
        )

    def _select_next_item(
        self, session_id: str, pending: list[QARecordRow], timer: AnswerTimer
    ) -> QARecordRow | None:
        """Thin convenience wrapper around `_rank_pending_items` returning
        just the top pick -- kept for callers/tests that only need one
        item. `_run_live_session` uses the full ranked list directly,
        since it needs multiple candidates for the semantic-duplicate
        check (see `_is_semantic_duplicate`)."""
        ranked = self._rank_pending_items(session_id, pending)
        return ranked[0] if ranked else None

    def _rank_pending_items(
        self, session_id: str, pending: list[QARecordRow]
    ) -> list[QARecordRow]:
        """Computes the two already-asked sets from real `qa_records`
        (the store I/O `planning.rank_pending_items()` deliberately has
        none of) and delegates the actual ordering decision to it -- see
        docs/system-design/27-phase-22-container-resumption-and-planning-
        split-design.md §27.3/§27.4 and that function's own docstring for
        the full rationale (FR15, design.md §7, Phase 13 §18.4)."""
        already_asked_targets = self._already_asked_targets(session_id)
        already_asked_categories = self._already_asked_categories(session_id)
        return rank_pending_items(pending, already_asked_targets, already_asked_categories)

    def _embed_text(self, text: str) -> list[float]:
        return self.embedding_client.embed([text])[0]

    def _seed_embedding_cache(self, session_id: str) -> None:
        """Populates the in-memory duplicate-check cache from
        already-asked questions. Needed on `resume()` -- a fresh
        `Orchestrator` instance starts with an empty cache -- and a
        cheap no-op on `start()` (nothing asked yet)."""
        for record in self.store.get_qa_records(session_id):
            if (
                record.status in (ASKED, ANSWERED)
                and record.question_text
                and record.question_id not in self._question_embeddings
            ):
                self._question_embeddings[record.question_id] = self._embed_text(record.question_text)

    def _nearest_asked(
        self, session_id: str, candidate_vec: list[float]
    ) -> tuple[str, float, str] | None:
        """(question id, cosine similarity, text) of the asked question
        nearest the candidate by embedding, or None if none has been cached."""
        nearest: tuple[str, float] | None = None
        for question_id, cached_vec in self._question_embeddings.items():
            similarity = _cosine_similarity(candidate_vec, cached_vec)
            if nearest is None or similarity > nearest[1]:
                nearest = (question_id, similarity)
        if nearest is None:
            return None
        question_id, similarity = nearest
        text = next(
            (r.question_text for r in self.store.get_qa_records(session_id) if r.question_id == question_id),
            None,
        )
        return question_id, similarity, text or ""

    def _duplicate_reason(
        self,
        session_id: str,
        candidate_text: str,
        candidate_vec: list[float],
        asked_texts: list[str],
    ) -> tuple[str, str] | None:
        """Why `candidate_text` repeats an earlier question, as (reason,
        the earlier question's text), or None if it does not. Three layers,
        cheapest first: word overlap, embedding similarity at or above
        QUESTION_SIMILARITY_THRESHOLD, then (Phase 28 §33.4) a model judge
        for the band just below it."""
        matched = find_lexical_duplicate(candidate_text, asked_texts)
        if matched is not None:
            return "word overlap", matched

        nearest = self._nearest_asked(session_id, candidate_vec)
        if nearest is None:
            return None
        question_id, similarity, earlier_text = nearest
        threshold = self.config.question_similarity_threshold
        if similarity >= threshold:
            return f"embedding similarity {similarity:.3f} to {question_id}", earlier_text
        if similarity < _PARAPHRASE_CHECK_FLOOR or not earlier_text:
            return None

        # In the band the score cannot settle: ask the model, once. Any
        # failure, or no opinion, means "not a duplicate": a broken judge
        # never shortens a session.
        try:
            verdict = self.llm_client.same_question(earlier_text, candidate_text)
        except Exception:  # noqa: BLE001 - see above
            logger.debug("Paraphrase judge raised; treating the candidate as new", exc_info=True)
            verdict = None
        duplicates_logger.info(
            "Paraphrase judge for session %s: similarity %.3f to %s -> %s | candidate: %s | earlier: %s",
            session_id,
            similarity,
            question_id,
            {True: "same fact", False: "different fact", None: "no opinion"}[verdict if isinstance(verdict, bool) else None],
            _brief(candidate_text),
            _brief(earlier_text),
        )
        if verdict is True:
            return f"model judge, similarity {similarity:.3f} to {question_id}", earlier_text
        return None

    def _is_semantic_duplicate(self, candidate_vec: list[float]) -> bool:
        """FR15's third and most accurate duplicate-avoidance layer --
        see docs/system-design/11-phase-6-session-loop-design.md §11.9
        for why the first two (exact target-file matching, category-
        breadth ordering) weren't enough on their own: different plan
        items can carry different `target_file`/`target_module` values
        and still land on essentially the same question, because the
        underlying code region only really supports one obvious angle.

        Compares against every previously-asked question's embedding
        this session via cosine similarity. Threshold is
        `QUESTION_SIMILARITY_THRESHOLD` (default 0.90, FR28) rather than
        hardcoded, since it depends on the embedding model in use and
        hasn't been empirically calibrated against real output.

        Advisory only, same discipline as the other two layers: the
        caller (`_run_live_session`) tries a bounded number of
        alternative candidates and only falls back to a flagged
        duplicate if nothing better turns up among them, rather than
        ever blocking the session on this check.
        """
        threshold = self.config.question_similarity_threshold
        return any(
            _cosine_similarity(candidate_vec, cached_vec) >= threshold
            for cached_vec in self._question_embeddings.values()
        )

    def _already_asked_categories(self, session_id: str) -> set[str]:
        """Categories already covered this session -- only counts items
        with status `asked`/`answered`."""
        return {
            r.category
            for r in self.store.get_qa_records(session_id)
            if r.status in (ASKED, ANSWERED)
        }

    def _already_asked_targets(self, session_id: str) -> set[str]:
        """Files/modules already covered this session (FR15). Only counts
        items with status `asked`/`answered`."""
        return {
            r.target_file or r.target_module
            for r in self.store.get_qa_records(session_id)
            if r.status in (ASKED, ANSWERED) and (r.target_file or r.target_module)
        }

    def _skip_duplicates(
        self, session_id: str, duplicates: list[tuple[QARecordRow, str]]
    ) -> None:
        """Mark each rejected duplicate skipped, keeping its generated text
        (Phase 29 §34.2), and say so."""
        for duplicate, duplicate_text in duplicates:
            self.store.mark_item_status(
                session_id,
                duplicate.question_id,
                SKIPPED_DUPLICATE_QUESTION,
                question_text=duplicate_text,
            )
        logger.info(
            "Skipped %d candidate question(s) for session %s: each duplicates an "
            "earlier question",
            len(duplicates),
            session_id,
        )

    def _answered_count(self, session_id: str) -> int:
        return sum(1 for r in self.store.get_qa_records(session_id) if r.status == ANSWERED)

    def _asked_count(self, session_id: str) -> int:
        """Questions that were really put to the candidate (asked or
        answered), as opposed to skipped or still pending."""
        return sum(
            1 for r in self.store.get_qa_records(session_id) if r.status in (ASKED, ANSWERED)
        )

    def _already_asked_question_texts(self, session_id: str) -> list[str]:
        """FR15's primary defense (docs/system-design/
        11-phase-6-session-loop-design.md §11.12): the actual text of
        every question asked this session, passed to the LLM as
        [AVOID_REPEATING] context so it can actively avoid generating
        something that tests substantially the same understanding --
        stronger than catching it after the fact via the embedding
        check, which is a backstop for when the model doesn't fully
        comply, not a replacement for this."""
        return [
            r.question_text
            for r in self.store.get_qa_records(session_id)
            if r.status in (ASKED, ANSWERED) and r.question_text
        ]

    def _maybe_queue_followup(self, session_id: str, item: QARecordRow, answer_text: str) -> None:
        """FR14. `classification_provider` defaults to the real `Evaluator`
        (see `__init__`), so this is live in every normal session, not
        just a dormant seam -- a stale Phase 6 comment here previously
        claimed `classify()` "always returns None" and this branch "never
        actually queues a follow-up yet", which stopped being true once
        Phase 7 wired in the real evaluator as the default. Still
        unreachable end-to-end only when a caller explicitly injects
        `NullClassificationProvider` (see the test of that name)."""
        classification = self.classification_provider.classify(item.question_id, answer_text)
        if classification not in ("partial", "incorrect"):
            return
        followup_depth = self._followup_depth(session_id, item)
        if followup_depth >= self.config.max_followup_depth:
            return
        followup = QuestionPlanItem(
            id=f"{item.question_id}_f{followup_depth + 1}",
            category=item.category,
            target_module=item.target_module,
            target_file=item.target_file,
            # docs/system-design/18-phase-13-architecture-tier-questions-
            # design.md §18.2 introduced this field after this follow-up
            # constructor already existed, and it was never updated to
            # carry it -- QuestionPlanItem's own docstring states the
            # invariant "set if and only if category == 'architecture'";
            # omitting it here silently violated that for every
            # follow-up to an architecture question. retrieval.py's
            # build_query() falls back to one generic, topic-less
            # architecture query whenever architecture_topic is None, so
            # every such follow-up -- regardless of which of the five
            # real topics its parent was actually about -- retrieved the
            # exact same grounding_context and tended to regenerate the
            # same or a near-identical question, observed live as five
            # of fourteen questions in one real session being literal
            # duplicates.
            architecture_topic=item.architecture_topic,
            is_followup_of=item.question_id,
        )
        self.store.add_followup_item(session_id, followup)

    def _followup_depth(self, session_id: str, item: QARecordRow) -> int:
        """How many follow-ups already exist under this item's root
        question -- unreachable in Phase 6 (see `_maybe_queue_followup`),
        kept simple since it's exercised directly by unit tests instead."""
        root_id = item.is_followup_of or item.question_id
        return sum(
            1 for r in self.store.get_qa_records(session_id) if r.is_followup_of == root_id
        )

    def _build_summary(self, session_id: str) -> SessionSummary:
        records = self.store.get_qa_records(session_id)
        session = self.store.get_session(session_id)
        skipped_statuses = {
            SKIPPED_NO_GROUNDING,
            SKIPPED_TIME_COLLAPSE,
            SKIPPED_DUPLICATE_TARGET,
            SKIPPED_DUPLICATE_QUESTION,
        }
        return SessionSummary(
            session_id=session_id,
            status=session.status if session else "UNKNOWN",
            questions_asked=sum(1 for r in records if r.status in (ASKED, ANSWERED)),
            questions_answered=sum(1 for r in records if r.status == ANSWERED),
            questions_skipped=sum(1 for r in records if r.status in skipped_statuses),
        )
