import pytest

from viva.config import (
    Config,
    ConfigError,
    OllamaHostSource,
    ollama_host_source,
    parse_ollama_host,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in (
        "LLM_MODEL",
        "EMBEDDING_MODEL",
        "TEMPERATURE",
        "OLLAMA_HOST",
        "VIVA_DURATION_MINUTES",
        "MAX_QUESTIONS",
        "MAX_FOLLOWUP_DEPTH",
        "SESSION_RETENTION_DAYS",
        "MAX_FILES",
        "TEST_FILE_QUOTA_PCT",
        "GITHUB_TOKEN",
        "MAP_REDUCE_BATCH_SIZE",
        "MAX_REDUCE_CONTEXT_TOKENS",
        "LINE_WINDOW_SIZE",
        "LINE_WINDOW_OVERLAP",
        "VECTOR_DB_PATH",
        "TOP_K_RETRIEVAL",
        "MAX_RETRIEVAL_DISTANCE",
        "SESSION_DB_PATH",
        "AVG_TIME_PER_CATEGORY_SECONDS",
        "QUESTION_SIMILARITY_THRESHOLD",
        "EVAL_FLUSH_TIMEOUT_SECONDS",
        "REPORT_MAX_ITEMS_PER_SECTION",
        "VOICE_ENABLED",
        "STT_MODEL_SIZE",
        "TTS_VOICE",
        "VOICE_CACHE_DIR",
        "VOICE_MAX_ANSWER_SECONDS",
        "VOICE_SILENCE_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(key, raising=False)


def test_missing_llm_model_raises(monkeypatch):
    with pytest.raises(ConfigError, match="LLM_MODEL"):
        Config.load(env_file=None)


def test_defaults_applied(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    config = Config.load(env_file=None)
    assert config.embedding_model == "nomic-embed-text"
    assert config.ollama_host == "http://127.0.0.1:11434"
    assert config.temperature == 0.3
    assert config.viva_duration_minutes == 30
    assert config.max_questions == 15  # Phase 13: 30 // 2, not a flat constant -- see below
    assert config.max_followup_depth == 1
    assert config.session_retention_days == 7
    assert config.max_files == 500
    assert config.test_file_quota_pct == 10
    assert config.github_token is None
    assert config.map_reduce_batch_size == 8
    assert config.max_reduce_context_tokens is None
    assert config.line_window_size == 60
    assert config.line_window_overlap == 15
    assert config.vector_db_path == "./data/chroma"
    assert config.top_k_retrieval == 5
    assert config.session_db_path == "./data/viva.db"
    assert config.avg_time_per_category_seconds == 180
    assert config.question_similarity_threshold == 0.90
    assert config.eval_flush_timeout_seconds == 60
    assert config.report_max_items_per_section == 10
    assert config.voice_enabled is False
    assert config.stt_model_size == "small"
    assert config.tts_voice == "en_US-lessac-medium"
    assert config.voice_cache_dir == "./data/voice_models"
    assert config.voice_max_answer_seconds == 120
    assert config.voice_silence_timeout_seconds == 2.5


def test_invalid_report_max_items_per_section_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("REPORT_MAX_ITEMS_PER_SECTION", "0")
    with pytest.raises(ConfigError, match="REPORT_MAX_ITEMS_PER_SECTION"):
        Config.load(env_file=None)


def test_report_max_items_per_section_accepts_a_custom_value(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("REPORT_MAX_ITEMS_PER_SECTION", "25")
    config = Config.load(env_file=None)
    assert config.report_max_items_per_section == 25


def test_invalid_eval_flush_timeout_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("EVAL_FLUSH_TIMEOUT_SECONDS", "0")
    with pytest.raises(ConfigError, match="EVAL_FLUSH_TIMEOUT_SECONDS"):
        Config.load(env_file=None)


def test_eval_flush_timeout_accepts_a_custom_value(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("EVAL_FLUSH_TIMEOUT_SECONDS", "15.5")
    config = Config.load(env_file=None)
    assert config.eval_flush_timeout_seconds == 15.5


def test_invalid_question_similarity_threshold_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("QUESTION_SIMILARITY_THRESHOLD", "1.5")
    with pytest.raises(ConfigError, match="QUESTION_SIMILARITY_THRESHOLD"):
        Config.load(env_file=None)


def test_zero_question_similarity_threshold_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("QUESTION_SIMILARITY_THRESHOLD", "0")
    with pytest.raises(ConfigError, match="QUESTION_SIMILARITY_THRESHOLD"):
        Config.load(env_file=None)


def test_invalid_avg_time_per_category_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("AVG_TIME_PER_CATEGORY_SECONDS", "0")
    with pytest.raises(ConfigError, match="AVG_TIME_PER_CATEGORY_SECONDS"):
        Config.load(env_file=None)


def test_empty_session_db_path_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("SESSION_DB_PATH", "   ")
    with pytest.raises(ConfigError, match="SESSION_DB_PATH"):
        Config.load(env_file=None)


def test_invalid_temperature_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("TEMPERATURE", "not-a-number")
    with pytest.raises(ConfigError, match="TEMPERATURE"):
        Config.load(env_file=None)


def test_out_of_range_temperature_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("TEMPERATURE", "5")
    with pytest.raises(ConfigError, match="TEMPERATURE"):
        Config.load(env_file=None)


def test_invalid_duration_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("VIVA_DURATION_MINUTES", "-5")
    with pytest.raises(ConfigError, match="VIVA_DURATION_MINUTES"):
        Config.load(env_file=None)


def test_max_followup_depth_allows_zero(monkeypatch):
    # 0 is a legitimate value (no follow-ups at all) -- unlike the strictly
    # positive fields, this must not raise.
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("MAX_FOLLOWUP_DEPTH", "0")
    config = Config.load(env_file=None)
    assert config.max_followup_depth == 0


def test_negative_max_followup_depth_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("MAX_FOLLOWUP_DEPTH", "-1")
    with pytest.raises(ConfigError, match="MAX_FOLLOWUP_DEPTH"):
        Config.load(env_file=None)


def test_invalid_max_questions_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("MAX_QUESTIONS", "0")
    with pytest.raises(ConfigError, match="MAX_QUESTIONS"):
        Config.load(env_file=None)


def test_max_questions_default_derives_from_viva_duration(monkeypatch):
    # Phase 13 (docs/system-design/18-phase-13-architecture-tier-
    # questions-design.md §18.5): no flat constant -- roughly one
    # question per two minutes of session time.
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("VIVA_DURATION_MINUTES", "10")
    config = Config.load(env_file=None)
    assert config.max_questions == 5


def test_max_questions_default_never_goes_below_one(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("VIVA_DURATION_MINUTES", "1")
    config = Config.load(env_file=None)
    assert config.max_questions == 1


def test_explicit_max_questions_overrides_duration_derived_default(monkeypatch):
    # An explicit MAX_QUESTIONS must still win over the duration-derived
    # default -- this is a default change, not a removal of the override.
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("VIVA_DURATION_MINUTES", "10")
    monkeypatch.setenv("MAX_QUESTIONS", "3")
    config = Config.load(env_file=None)
    assert config.max_questions == 3


def test_max_questions_explicit_flag_true_when_env_var_set(monkeypatch):
    # Phase 13 follow-up (docs/system-design/18-phase-13-architecture-
    # tier-questions-design.md §18.7): Orchestrator.start() needs this
    # flag to know whether a per-session duration_minutes override
    # should reshape the plan's budget, or whether an explicit pin
    # should be left alone regardless of what any session asks for.
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("MAX_QUESTIONS", "3")
    config = Config.load(env_file=None)
    assert config.max_questions_explicit is True


def test_max_questions_explicit_flag_false_when_derived(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    config = Config.load(env_file=None)
    assert config.max_questions_explicit is False


def test_invalid_max_files_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("MAX_FILES", "not-a-number")
    with pytest.raises(ConfigError, match="MAX_FILES"):
        Config.load(env_file=None)


def test_test_file_quota_pct_over_100_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("TEST_FILE_QUOTA_PCT", "150")
    with pytest.raises(ConfigError, match="TEST_FILE_QUOTA_PCT"):
        Config.load(env_file=None)


def test_test_file_quota_pct_zero_allowed(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("TEST_FILE_QUOTA_PCT", "0")
    config = Config.load(env_file=None)
    assert config.test_file_quota_pct == 0


def test_github_token_blank_is_none(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("GITHUB_TOKEN", "   ")
    config = Config.load(env_file=None)
    assert config.github_token is None


def test_github_token_set_is_kept(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_example123")
    config = Config.load(env_file=None)
    assert config.github_token == "ghp_example123"


def test_max_reduce_context_tokens_unset_is_none(monkeypatch):
    # Deliberately left unset in .env.example -- Phase 3 computes this at
    # runtime as a fraction of the model's context window, so None must be
    # accepted rather than required.
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    config = Config.load(env_file=None)
    assert config.max_reduce_context_tokens is None


def test_max_reduce_context_tokens_invalid_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("MAX_REDUCE_CONTEXT_TOKENS", "-100")
    with pytest.raises(ConfigError, match="MAX_REDUCE_CONTEXT_TOKENS"):
        Config.load(env_file=None)


def test_max_retrieval_distance_unset_defaults_to_085(monkeypatch):
    # Phase 16 Patch B (docs/system-design/22-phase-16-grading-integrity-
    # observability-design.md §22.2.2): real data from three repos
    # across five categories informed this default -- Patch A shipped
    # unset meaning "don't filter" since no threshold could be picked
    # without that data yet.
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    config = Config.load(env_file=None)
    assert config.max_retrieval_distance == 0.85


def test_max_retrieval_distance_valid_value_overrides_the_default(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("MAX_RETRIEVAL_DISTANCE", "1.25")
    config = Config.load(env_file=None)
    assert config.max_retrieval_distance == 1.25


def test_max_retrieval_distance_non_numeric_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("MAX_RETRIEVAL_DISTANCE", "not-a-number")
    with pytest.raises(ConfigError, match="MAX_RETRIEVAL_DISTANCE"):
        Config.load(env_file=None)


def test_max_retrieval_distance_non_positive_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("MAX_RETRIEVAL_DISTANCE", "0")
    with pytest.raises(ConfigError, match="MAX_RETRIEVAL_DISTANCE"):
        Config.load(env_file=None)


def test_line_window_overlap_equal_to_size_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("LINE_WINDOW_SIZE", "60")
    monkeypatch.setenv("LINE_WINDOW_OVERLAP", "60")
    with pytest.raises(ConfigError, match="LINE_WINDOW_OVERLAP"):
        Config.load(env_file=None)


def test_line_window_overlap_zero_allowed(monkeypatch):
    # 0 is a legitimate value (non-overlapping windows) -- unlike
    # LINE_WINDOW_SIZE, this must not raise.
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("LINE_WINDOW_OVERLAP", "0")
    config = Config.load(env_file=None)
    assert config.line_window_overlap == 0


def test_invalid_top_k_retrieval_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("TOP_K_RETRIEVAL", "0")
    with pytest.raises(ConfigError, match="TOP_K_RETRIEVAL"):
        Config.load(env_file=None)


def test_empty_vector_db_path_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("VECTOR_DB_PATH", "   ")
    with pytest.raises(ConfigError, match="VECTOR_DB_PATH"):
        Config.load(env_file=None)


def test_voice_enabled_accepts_true(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("VOICE_ENABLED", "true")
    config = Config.load(env_file=None)
    assert config.voice_enabled is True


def test_voice_enabled_invalid_value_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("VOICE_ENABLED", "maybe")
    with pytest.raises(ConfigError, match="VOICE_ENABLED"):
        Config.load(env_file=None)


def test_stt_model_size_accepts_a_valid_size(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("STT_MODEL_SIZE", "small")
    config = Config.load(env_file=None)
    assert config.stt_model_size == "small"


def test_stt_model_size_rejects_unknown_size(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("STT_MODEL_SIZE", "extra-large")
    with pytest.raises(ConfigError, match="STT_MODEL_SIZE"):
        Config.load(env_file=None)


def test_empty_tts_voice_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("TTS_VOICE", "   ")
    with pytest.raises(ConfigError, match="TTS_VOICE"):
        Config.load(env_file=None)


def test_tts_voice_accepts_any_nonempty_value(monkeypatch):
    # Deliberately not validated against Piper's voice catalog -- see
    # config.py's field comment and GITHUB_TOKEN's precedent above.
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("TTS_VOICE", "en_GB-alan-medium")
    config = Config.load(env_file=None)
    assert config.tts_voice == "en_GB-alan-medium"


def test_empty_voice_cache_dir_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("VOICE_CACHE_DIR", "   ")
    with pytest.raises(ConfigError, match="VOICE_CACHE_DIR"):
        Config.load(env_file=None)


def test_invalid_voice_max_answer_seconds_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("VOICE_MAX_ANSWER_SECONDS", "0")
    with pytest.raises(ConfigError, match="VOICE_MAX_ANSWER_SECONDS"):
        Config.load(env_file=None)


def test_invalid_voice_silence_timeout_raises(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("VOICE_SILENCE_TIMEOUT_SECONDS", "-1")
    with pytest.raises(ConfigError, match="VOICE_SILENCE_TIMEOUT_SECONDS"):
        Config.load(env_file=None)


def test_voice_silence_timeout_accepts_a_custom_value(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("VOICE_SILENCE_TIMEOUT_SECONDS", "4")
    config = Config.load(env_file=None)
    assert config.voice_silence_timeout_seconds == 4


# docs/system-design/27-phase-22-container-resumption-and-planning-split-
# design.md §27.12: OLLAMA_HOST is Ollama's *server bind* setting (docs say
# to set it to 0.0.0.0) but viva reads the same name as the *client* URL,
# and Windows cannot connect to 0.0.0.0. A bind-all host is rewritten to
# 127.0.0.1 (Phase 37: not `localhost`, which Windows tries as ::1 first and
# pays about two seconds for on every new connection); every other value must
# pass through untouched.

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.0.0.0", "127.0.0.1"),
        ("0.0.0.0:11434", "127.0.0.1:11434"),
        ("http://0.0.0.0:11434", "http://127.0.0.1:11434"),
        ("https://0.0.0.0:8443/api", "https://127.0.0.1:8443/api"),
        ("[::]:11434", "127.0.0.1:11434"),
        ("http://[::]:11434", "http://127.0.0.1:11434"),
        ("::", "127.0.0.1"),
        ("  0.0.0.0  ", "127.0.0.1"),
    ],
)
def test_bind_all_ollama_host_becomes_loopback(monkeypatch, raw, expected):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("OLLAMA_HOST", raw)
    assert Config.load(env_file=None).ollama_host == expected


@pytest.mark.parametrize(
    "raw",
    [
        "localhost",
        "http://localhost:11434",
        "http://127.0.0.1:11434",
        "http://192.168.1.5:11434",
        "http://host.docker.internal:11434",
        "http://0.0.0.0.example.com:11434",
        "myhost:11434",
    ],
)
def test_other_ollama_hosts_pass_through_unchanged(monkeypatch, raw):
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setenv("OLLAMA_HOST", raw)
    assert Config.load(env_file=None).ollama_host == raw


# --- ollama_host_source: which layer supplied OLLAMA_HOST (Phase 37, F2) ---


def _write_env(tmp_path, text):
    path = tmp_path / ".env"
    path.write_text(text)
    return str(path)


def test_ollama_host_source_is_the_default_when_nothing_sets_it(tmp_path):
    result = ollama_host_source({}, env_file=str(tmp_path / "missing.env"))

    assert result == OllamaHostSource(source="default", ignored_dotenv=None)


def test_ollama_host_source_is_the_process_environment_when_dotenv_is_silent(tmp_path):
    env_file = _write_env(tmp_path, "LLM_MODEL=x\n")

    result = ollama_host_source({"OLLAMA_HOST": "127.0.0.1:11434"}, env_file=env_file)

    assert result == OllamaHostSource(source="process environment", ignored_dotenv=None)


def test_ollama_host_source_is_dotenv_when_the_environment_has_not_loaded_it_yet(tmp_path):
    env_file = _write_env(tmp_path, "OLLAMA_HOST=http://192.168.1.5:11434\n")

    assert ollama_host_source({}, env_file=env_file).source == ".env"


def test_ollama_host_source_is_dotenv_when_both_hold_the_same_value(tmp_path):
    # After Config.load() python-dotenv has copied the .env value into the
    # environment, so equal values are what a .env-only setup looks like.
    env_file = _write_env(tmp_path, "OLLAMA_HOST=http://192.168.1.5:11434\n")

    result = ollama_host_source({"OLLAMA_HOST": "http://192.168.1.5:11434"}, env_file=env_file)

    assert result == OllamaHostSource(source=".env", ignored_dotenv=None)


def test_ollama_host_source_reports_an_ignored_dotenv_value(tmp_path):
    env_file = _write_env(tmp_path, "OLLAMA_HOST=http://localhost:11434\n")

    result = ollama_host_source({"OLLAMA_HOST": "127.0.0.1:11434"}, env_file=env_file)

    assert result == OllamaHostSource(
        source="process environment", ignored_dotenv="http://localhost:11434"
    )


def test_ollama_host_source_without_an_env_file_argument_ignores_dotenv():
    assert ollama_host_source({"OLLAMA_HOST": "x:1"}, env_file=None).source == "process environment"


# --- the same host written two ways is not an override (found in a real run) ---


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("localhost:11434", ("http", "localhost", 11434)),
        ("http://127.0.0.1:11434", ("http", "127.0.0.1", 11434)),
        ("127.0.0.1", ("http", "127.0.0.1", 11434)),
        ("HTTP://LocalHost:11434/", ("http", "localhost", 11434)),
        ("[::1]:11434", ("http", "::1", 11434)),
        ("https://ollama.example.com", ("https", "ollama.example.com", 443)),
        ("http://host.docker.internal:11434/api", ("http", "host.docker.internal", 11434)),
    ],
)
def test_parse_ollama_host(value, expected):
    assert parse_ollama_host(value) == expected


def test_parse_ollama_host_rejects_an_empty_value():
    with pytest.raises(ValueError):
        parse_ollama_host("  ")


def test_the_same_host_spelled_differently_is_not_reported_as_ignored(tmp_path):
    # `cp .env.example .env` gives http://127.0.0.1:11434 while the Windows
    # variable holds 127.0.0.1:11434: one host, written two ways.
    env_file = _write_env(tmp_path, "OLLAMA_HOST=http://127.0.0.1:11434\n")

    result = ollama_host_source({"OLLAMA_HOST": "127.0.0.1:11434"}, env_file=env_file)

    assert result == OllamaHostSource(source="process environment", ignored_dotenv=None)


def test_case_and_a_trailing_slash_do_not_make_a_host_different(tmp_path):
    env_file = _write_env(tmp_path, "OLLAMA_HOST=HTTP://LocalHost:11434/\n")

    result = ollama_host_source({"OLLAMA_HOST": "localhost"}, env_file=env_file)

    assert result.ignored_dotenv is None


def test_localhost_and_127_0_0_1_are_still_different_hosts(tmp_path):
    # They are the same machine but not the same name, and the name is what
    # cost two seconds in Phase 37, so an override between them is reported.
    env_file = _write_env(tmp_path, "OLLAMA_HOST=http://localhost:11434\n")

    result = ollama_host_source({"OLLAMA_HOST": "127.0.0.1:11434"}, env_file=env_file)

    assert result.ignored_dotenv == "http://localhost:11434"


def test_an_unparseable_dotenv_value_is_reported_as_ignored(tmp_path):
    env_file = _write_env(tmp_path, "OLLAMA_HOST=\n")

    result = ollama_host_source({"OLLAMA_HOST": "127.0.0.1:11434"}, env_file=env_file)

    assert result.ignored_dotenv == ""
