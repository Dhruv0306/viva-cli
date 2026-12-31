"""Environment-file configuration loading (FR28).

Phase 0 scope was only the handful of settings the walking skeleton actually
touched (LLM model, temperature, Ollama host, viva duration). Phase 1 (see
docs/plan.md) extends validation to every tunable in `.env.example` /
README.md's configuration table, so a bad value fails fast at startup rather
than surfacing as a confusing error deep in a later phase's pipeline code.

Two fields are deliberately *not* strictly validated here:

- `MAX_REDUCE_CONTEXT_TOKENS` is left unset in `.env.example` on purpose --
  it's computed as a fraction of `LLM_MODEL`'s context window at runtime by
  Phase 3 (docs/system-design/06-cli-contract-and-profile-scaling.md §6.2),
  not hardcoded. Config only checks it's a positive int *if* the user has
  set it; `None` is a valid, expected value.
- `GITHUB_TOKEN` is optional (public repos don't need one) and is not
  format-validated -- GitHub's token formats change over time, and the
  first real use of it (Phase 2 ingestion) will surface an invalid token
  clearly enough via the GitHub API's own error.
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values, load_dotenv


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


# Ollama's own docs say to set OLLAMA_HOST=0.0.0.0 on the machine running
# the *server*, where it means "listen on every interface". viva reads the
# same variable name as the *client* URL, and connecting to 0.0.0.0 works on
# Linux/macOS (treated as localhost) but fails on Windows. A bind-all host
# is therefore rewritten to 127.0.0.1; anything else is left exactly as
# given. See docs/system-design/27-phase-22-container-resumption-and-
# planning-split-design.md §27.12.
#
# 127.0.0.1 and not `localhost` (Phase 37, docs/system-design/42-phase-37-
# ollama-host-diagnosis-design.md §42.9): `localhost` resolves to ::1 first on
# Windows, nothing listens there, and every new connection to the name paid
# about two seconds for the refusal before IPv4 answered. Ollama binds IPv4 by
# default, so the address is the safer default. `localhost` still works when
# written explicitly.
DEFAULT_OLLAMA_HOST = "http://127.0.0.1:11434"
_BIND_ALL_HOST = re.compile(
    r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*://)?"
    r"(?P<host>0\.0\.0\.0|\[::\])"
    r"(?P<rest>(?::\d+)?(?:/.*)?)$"
)


def _normalize_ollama_host(value: str) -> str:
    """Return `value` with a bind-all host (0.0.0.0, [::], or a bare ::)
    replaced by 127.0.0.1, keeping any scheme, port and path."""
    value = value.strip()
    if value == "::":
        return "127.0.0.1"
    match = _BIND_ALL_HOST.match(value)
    if match is None:
        return value
    return f"{match.group('scheme') or ''}127.0.0.1{match.group('rest')}"


_SCHEME = re.compile(r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*)://")


def parse_ollama_host(value: str) -> tuple[str, str, int]:
    """(scheme, host, port) the way the `ollama` client reads a host string: no
    scheme means http, no port means 11434 (443 for https), a path is ignored
    and an IPv6 address is written in brackets. The host is lower-cased."""
    value = value.strip()
    if not value:
        raise ValueError("empty host")
    match = _SCHEME.match(value)
    scheme = match.group("scheme").lower() if match else "http"
    rest = value[match.end():] if match else value
    netloc = rest.split("/", 1)[0]
    default_port = 443 if scheme == "https" else 11434
    if netloc.startswith("["):
        host, _, tail = netloc[1:].partition("]")
        port = int(tail[1:]) if tail.startswith(":") and tail[1:] else default_port
    elif netloc.count(":") == 1:
        host, _, port_text = netloc.partition(":")
        port = int(port_text) if port_text else default_port
    else:
        host, port = netloc, default_port
    return scheme, host.lower(), port


def _same_host(a: str, b: str) -> bool:
    """True when two OLLAMA_HOST strings name the same scheme, host and port,
    however they are spelled. `localhost` and `127.0.0.1` stay different."""
    try:
        return parse_ollama_host(a) == parse_ollama_host(b)
    except ValueError:
        return False


@dataclass(frozen=True)
class OllamaHostSource:
    """Which layer supplied OLLAMA_HOST (Phase 37, docs/system-design/42-
    phase-37-ollama-host-diagnosis-design.md §42.11, F2)."""

    source: str  # "default", "process environment" or ".env"
    ignored_dotenv: str | None = None  # a differing .env value the environment overrides


def ollama_host_source(
    environ: Mapping[str, str], env_file: str | None = ".env"
) -> OllamaHostSource:
    """Say where the host viva uses came from.

    Precedence is the process environment, then `.env`, then the default,
    because `load_dotenv` does not override a variable that is already set.
    `environ` is normally `os.environ` read after `Config.load()`, by which
    time python-dotenv has copied the `.env` value into it, so equal values
    mean "`.env`". A Windows user or machine variable only reaches a process
    started after it was set, which is exactly how a `.env` line can seem to
    be ignored (§42.9).
    """
    dotenv_value = None
    if env_file and Path(env_file).is_file():
        dotenv_value = dotenv_values(env_file).get("OLLAMA_HOST")
    value = environ.get("OLLAMA_HOST")
    if value is None:
        return OllamaHostSource("default" if dotenv_value is None else ".env")
    if dotenv_value is None:
        return OllamaHostSource("process environment")
    if value == dotenv_value:
        return OllamaHostSource(".env")
    if _same_host(value, dotenv_value):
        # One host written two ways, e.g. `cp .env.example .env` next to a
        # Windows variable: the environment still wins, but nothing is lost.
        return OllamaHostSource("process environment")
    return OllamaHostSource("process environment", ignored_dotenv=dotenv_value)


def _get_positive_int(name: str, default: str) -> int:
    raw = os.getenv(name, default)
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be positive, got {value}")
    return value


def _get_non_negative_int(name: str, default: str) -> int:
    raw = os.getenv(name, default)
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if value < 0:
        raise ConfigError(f"{name} must be zero or positive, got {value}")
    return value


def _get_unit_interval_float(name: str, default: str) -> float:
    """Parses a float in (0.0, 1.0] -- used for similarity thresholds."""
    raw = os.getenv(name, default)
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc
    if not (0.0 < value <= 1.0):
        raise ConfigError(f"{name} must be between 0 and 1 (exclusive of 0), got {value}")
    return value


def _get_positive_float(name: str, default: str) -> float:
    raw = os.getenv(name, default)
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be positive, got {value}")
    return value


def _get_bool(name: str, default: str) -> bool:
    raw = os.getenv(name, default).strip().lower()
    if raw in ("true", "1", "yes", "on"):
        return True
    if raw in ("false", "0", "no", "off"):
        return False
    raise ConfigError(f"{name} must be a boolean (true/false), got {raw!r}")


_WHISPER_MODEL_SIZES = frozenset({"tiny", "base", "small", "medium", "large", "large-v3"})


def _get_optional_positive_int(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer if set, got {raw!r}") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be positive if set, got {value}")
    return value


def _get_optional_positive_float(name: str) -> float | None:
    # docs/system-design/22-phase-16-grading-integrity-observability-
    # design.md §22.2.3 -- mirrors _get_optional_positive_int() exactly.
    # An unset env var returns None here; MAX_RETRIEVAL_DISTANCE's own
    # call site in Config.load() is what turns that into a real default
    # (0.85, as of Phase 16 Patch B) rather than leaving the resolved
    # Config with no filtering -- this helper itself stays a generic
    # "optional positive float from the environment" primitive.
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number if set, got {raw!r}") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be positive if set, got {value}")
    return value


@dataclass(frozen=True)
class Config:
    # --- LLM / Embeddings (Ollama) ---
    llm_model: str
    embedding_model: str
    temperature: float
    ollama_host: str

    # --- Session ---
    viva_duration_minutes: int
    max_questions: int
    # Phase 13 (docs/system-design/18-phase-13-architecture-tier-
    # questions-design.md §18.5): True iff MAX_QUESTIONS was set
    # explicitly rather than derived from viva_duration_minutes.
    # Orchestrator.start() needs this to decide whether a per-session
    # duration_minutes override should reshape the plan's budget, or
    # whether an explicit pin takes precedence over any session's
    # chosen duration -- see §18.7 for why the derived value alone
    # can't answer that question.
    max_questions_explicit: bool
    max_followup_depth: int
    session_retention_days: int

    # --- Ingestion / Sampling ---
    max_files: int
    test_file_quota_pct: int
    github_token: str | None

    # --- Analysis ---
    map_reduce_batch_size: int
    max_reduce_context_tokens: int | None
    line_window_size: int
    line_window_overlap: int

    # --- RAG ---
    vector_db_path: str
    top_k_retrieval: int
    # None disables filtering entirely -- Config.load() itself never
    # produces None anymore as of Phase 16 Patch B (defaults to a real
    # 0.85, see that call site), but the field stays Optional so direct
    # construction (tests, or any future caller) can still opt out.
    max_retrieval_distance: float | None

    # --- Session persistence / loop (Phase 6, docs/design.md §8) ---
    session_db_path: str
    # NOTE: currently unused by the Orchestrator's question-selection logic
    # (see orchestrator.py's _select_next_item docstring) -- an earlier
    # version used this to gate a one-time "collapse to breadth" decision
    # made at session start, which proved harmful (permanently capped
    # short sessions at exactly `categories` questions regardless of
    # actual pacing). Left defined rather than removed, to avoid another
    # config-shape ripple across the test suite; kept here as a flag for
    # anyone who goes looking for what reads it and finds nothing.
    avg_time_per_category_seconds: int
    question_similarity_threshold: float

    # --- Evaluation (Phase 7, docs/system-design/12-phase-7-evaluator-design.md) ---
    # Bound on how long FINALIZING_EVALS waits for the Evaluator's
    # background worker thread to drain before giving up and marking
    # whatever's left needs_review (§12.6) -- session end must never hang
    # indefinitely on one stuck model call.
    eval_flush_timeout_seconds: float

    # --- Reporting (Phase 8, docs/system-design/13-phase-8-report-design.md) ---
    # Cap on strengths/weaknesses items per section after dedup (§13.4/13.6)
    # -- keeps the top-level report scannable rather than dumping every
    # did_well/missed/did_wrong entry across a full session.
    report_max_items_per_section: int

    # --- Voice I/O (Phase 11, docs/system-design/16-phase-11-voice-io-design.md) ---
    voice_enabled: bool
    # Validated against faster-whisper's known model sizes (§16.7) so a
    # typo fails fast at load time rather than inside the STT call.
    # Default is "small", not "base" -- real-world testing (design doc
    # §16.9) found "base" too inaccurate for grading fidelity on
    # technical answers; "small" trades a slower first load and a
    # somewhat slower transcription for meaningfully better accuracy.
    stt_model_size: str
    # Not format-validated against Piper's voice catalog -- that list is
    # fetched from Piper's model repository and changes over time, same
    # reasoning as GITHUB_TOKEN above.
    tts_voice: str
    voice_cache_dir: str
    # Hard safety-net cap on a single recording, independent of the
    # silence-based cutoff below (§16.3).
    voice_max_answer_seconds: int
    # Seconds of below-threshold amplitude after speech has been detected
    # before record() stops on its own (§16.3's energy-based cutoff).
    voice_silence_timeout_seconds: float

    # --- Web serve (Phase 15/20, docs/system-design/
    # 25-phase-20-serve-hardening-onboarding-design.md §25.2) ---
    # Process-wide, not per-caller -- create_app() generates exactly one
    # shared token per `viva serve` process, so there's no per-caller
    # identity to key a per-token limit on. Applies to both
    # start_session() and resume_session() (both spawn a live thread),
    # unconditionally, loopback included -- one code path, and a default
    # high enough that a solo user with a couple of browser tabs open
    # never hits it in practice.
    max_concurrent_sessions: int

    @classmethod
    def load(cls, env_file: str | None = ".env") -> Config:
        """Load configuration from environment variables.

        Reads a `.env` file (if present) via python-dotenv, then reads from
        the process environment so real environment variables can still
        override `.env` for CI/deployment use cases.
        """
        if env_file:
            load_dotenv(env_file)

        llm_model = os.getenv("LLM_MODEL", "").strip()
        if not llm_model:
            raise ConfigError(
                "LLM_MODEL is not set. Copy .env.example to .env and set "
                "LLM_MODEL to an Ollama model tag you've pulled, e.g. "
                "`ollama pull qwen2.5-coder:7b`."
            )

        embedding_model = os.getenv("EMBEDDING_MODEL", "nomic-embed-text").strip()
        ollama_host = _normalize_ollama_host(
            os.getenv("OLLAMA_HOST", DEFAULT_OLLAMA_HOST)
        )

        temperature_raw = os.getenv("TEMPERATURE", "0.3")
        try:
            temperature = float(temperature_raw)
        except ValueError as exc:
            raise ConfigError(
                f"TEMPERATURE must be a number, got {temperature_raw!r}"
            ) from exc
        if not 0.0 <= temperature <= 2.0:
            raise ConfigError(
                f"TEMPERATURE must be between 0.0 and 2.0, got {temperature}"
            )

        viva_duration_minutes = _get_positive_int("VIVA_DURATION_MINUTES", "30")
        # Phase 13 (docs/system-design/18-phase-13-architecture-tier-
        # questions-design.md §18.5): when MAX_QUESTIONS isn't explicitly
        # set, derive it from session length instead of a flat constant --
        # roughly one question per two minutes, matching the pace a
        # 2-minute-per-answer session was already implicitly assuming.
        # MAX_QUESTIONS still wins when a caller sets it explicitly, so
        # this only changes the default, not the override.
        default_max_questions = str(max(1, viva_duration_minutes // 2))
        max_questions_explicit = os.getenv("MAX_QUESTIONS") is not None
        max_questions = _get_positive_int("MAX_QUESTIONS", default_max_questions)
        # 0 is a legitimate choice here (no follow-ups at all), so this is
        # non-negative rather than strictly positive like the others.
        max_followup_depth = _get_non_negative_int("MAX_FOLLOWUP_DEPTH", "1")
        session_retention_days = _get_positive_int("SESSION_RETENTION_DAYS", "7")

        max_files = _get_positive_int("MAX_FILES", "500")

        test_file_quota_pct = _get_non_negative_int("TEST_FILE_QUOTA_PCT", "10")
        if test_file_quota_pct > 100:
            raise ConfigError(
                f"TEST_FILE_QUOTA_PCT must be between 0 and 100, got {test_file_quota_pct}"
            )

        github_token = os.getenv("GITHUB_TOKEN", "").strip() or None

        map_reduce_batch_size = _get_positive_int("MAP_REDUCE_BATCH_SIZE", "8")
        max_reduce_context_tokens = _get_optional_positive_int("MAX_REDUCE_CONTEXT_TOKENS")

        line_window_size = _get_positive_int("LINE_WINDOW_SIZE", "60")
        line_window_overlap = _get_non_negative_int("LINE_WINDOW_OVERLAP", "15")
        if line_window_overlap >= line_window_size:
            raise ConfigError(
                "LINE_WINDOW_OVERLAP must be smaller than LINE_WINDOW_SIZE, got "
                f"overlap={line_window_overlap} size={line_window_size}"
            )

        vector_db_path = os.getenv("VECTOR_DB_PATH", "./data/chroma").strip()
        if not vector_db_path:
            raise ConfigError("VECTOR_DB_PATH must not be empty if set")

        top_k_retrieval = _get_positive_int("TOP_K_RETRIEVAL", "5")
        # Phase 16 Patch A shipped this disabled (None) -- no threshold
        # could be picked without real data. Patch B sets a real default
        # once that logging produced it: 0.85 sits above every real-
        # content sample collected across three repos and five
        # categories (architecture's five topics at 0.54-0.65,
        # implementation_detail/tech_choice_rationale at 0.69-0.79) and
        # below the one thin-repo sample collected (octocat/Hello-World
        # at 0.91-0.95). See docs/system-design/22-phase-16-grading-
        # integrity-observability-design.md §22.2.2 for the full data
        # and reasoning. An explicit MAX_RETRIEVAL_DISTANCE still
        # overrides this, same as before.
        max_retrieval_distance = _get_optional_positive_float("MAX_RETRIEVAL_DISTANCE")
        if max_retrieval_distance is None:
            max_retrieval_distance = 0.85

        session_db_path = os.getenv("SESSION_DB_PATH", "./data/viva.db").strip()
        if not session_db_path:
            raise ConfigError("SESSION_DB_PATH must not be empty if set")

        # Used by the Orchestrator's time-budget collapse check
        # (docs/design.md §7: "remaining_time / avg_time_per_remaining_category")
        # -- a tunable estimate rather than a hardcoded guess, per FR28, since
        # actual answer pacing varies a lot by person and by repo complexity.
        # NOTE: currently unused by selection logic -- see config.py's field
        # comment and docs/system-design/11-phase-6-session-loop-design.md §11.9.
        avg_time_per_category_seconds = _get_positive_int(
            "AVG_TIME_PER_CATEGORY_SECONDS", "180"
        )

        # Cosine-similarity threshold (embedding space) above which a
        # freshly generated question is treated as a likely duplicate of
        # one already asked this session -- FR15's third and most accurate
        # duplicate-avoidance layer (docs/system-design/
        # 11-phase-6-session-loop-design.md §11.9). A tunable per FR28
        # rather than a hardcoded guess, since it depends on the actual
        # embedding model in use and hasn't been empirically calibrated.
        question_similarity_threshold = _get_unit_interval_float(
            "QUESTION_SIMILARITY_THRESHOLD", "0.90"
        )

        # docs/system-design/12-phase-7-evaluator-design.md §12.6:
        # FINALIZING_EVALS's bound on draining the Evaluator's background
        # worker before giving up on whatever's left.
        eval_flush_timeout_seconds = _get_positive_float("EVAL_FLUSH_TIMEOUT_SECONDS", "60")

        # docs/system-design/13-phase-8-report-design.md §13.6.
        report_max_items_per_section = _get_positive_int("REPORT_MAX_ITEMS_PER_SECTION", "10")

        # docs/system-design/16-phase-11-voice-io-design.md §16.7.
        voice_enabled = _get_bool("VOICE_ENABLED", "false")

        stt_model_size = os.getenv("STT_MODEL_SIZE", "small").strip()
        if stt_model_size not in _WHISPER_MODEL_SIZES:
            raise ConfigError(
                "STT_MODEL_SIZE must be one of "
                f"{sorted(_WHISPER_MODEL_SIZES)}, got {stt_model_size!r}"
            )

        tts_voice = os.getenv("TTS_VOICE", "en_US-lessac-medium").strip()
        if not tts_voice:
            raise ConfigError("TTS_VOICE must not be empty if set")

        voice_cache_dir = os.getenv("VOICE_CACHE_DIR", "./data/voice_models").strip()
        if not voice_cache_dir:
            raise ConfigError("VOICE_CACHE_DIR must not be empty if set")

        voice_max_answer_seconds = _get_positive_int("VOICE_MAX_ANSWER_SECONDS", "120")
        voice_silence_timeout_seconds = _get_positive_float(
            "VOICE_SILENCE_TIMEOUT_SECONDS", "2.5"
        )

        max_concurrent_sessions = _get_positive_int("MAX_CONCURRENT_SESSIONS", "5")

        return cls(
            llm_model=llm_model,
            embedding_model=embedding_model,
            temperature=temperature,
            ollama_host=ollama_host,
            viva_duration_minutes=viva_duration_minutes,
            max_questions=max_questions,
            max_questions_explicit=max_questions_explicit,
            max_followup_depth=max_followup_depth,
            session_retention_days=session_retention_days,
            max_files=max_files,
            test_file_quota_pct=test_file_quota_pct,
            github_token=github_token,
            map_reduce_batch_size=map_reduce_batch_size,
            max_reduce_context_tokens=max_reduce_context_tokens,
            line_window_size=line_window_size,
            line_window_overlap=line_window_overlap,
            vector_db_path=vector_db_path,
            top_k_retrieval=top_k_retrieval,
            max_retrieval_distance=max_retrieval_distance,
            session_db_path=session_db_path,
            avg_time_per_category_seconds=avg_time_per_category_seconds,
            question_similarity_threshold=question_similarity_threshold,
            eval_flush_timeout_seconds=eval_flush_timeout_seconds,
            report_max_items_per_section=report_max_items_per_section,
            voice_enabled=voice_enabled,
            stt_model_size=stt_model_size,
            tts_voice=tts_voice,
            voice_cache_dir=voice_cache_dir,
            voice_max_answer_seconds=voice_max_answer_seconds,
            voice_silence_timeout_seconds=voice_silence_timeout_seconds,
            max_concurrent_sessions=max_concurrent_sessions,
        )
