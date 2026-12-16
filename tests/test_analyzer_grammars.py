"""Phase 32 (docs/system-design/37-phase-32-grammar-download-failure-design.md):
one grammar download attempt per analysis run, a download failure that is
not a parse failure, and the stats that report it.
"""
from __future__ import annotations

import logging
import shutil
from pathlib import Path

import pytest
from tree_sitter_language_pack import DownloadError

import viva.analyzer as analyzer_pkg
import viva.analyzer.extract as extract_module
import viva.analyzer.grammars as grammars_module
import viva.ingest as ingest_pkg
from viva.analyzer import analyze_repo
from viva.analyzer.extract import analyze_file
from viva.analyzer.grammars import ensure_grammars
from viva.analyzer.languages import _LANGUAGE_MAP, supported_language_keys
from viva.analyzer.models import AnalysisStats, FileAnalysis
from viva.config import Config
from viva.ingest import ingest_repo
from viva.ingest.clone import ClonedRepo
from viva.llm_client import LLMClient
from viva.profile import ProjectProfile

WINDOW, OVERLAP = 60, 15
FIXTURES_DIR = Path(__file__).parent / "fixtures" / "golden_repos"


class _FakeLLMClient(LLMClient):
    """Deterministic stand-in -- no real Ollama call, no schema
    validation concerns (summaries are free text, see LLMClient.summarize_file
    docstring)."""

    def __init__(self) -> None:
        self.summarize_calls = 0
        self.reduce_calls = 0

    def classify_answer(self, *a, **k):
        raise NotImplementedError

    def generate_feedback(self, *a, **k):
        raise NotImplementedError

    def summarize_file(self, path, language, content_excerpt, target_tokens):
        self.summarize_calls += 1
        return f"summary of {path}"

    def reduce(self, label, summaries, target_tokens):
        self.reduce_calls += 1
        return f"reduced({label}, {len(summaries)} items)"

    def generate_question(self, category, target_module, grounding_context, target_file=None, avoid_questions=None, architecture_topic=None):
        raise NotImplementedError


def _config(max_files: int = 500, map_reduce_batch_size: int = 8, max_reduce_context_tokens=None) -> Config:
    return Config(
        llm_model="test-model", embedding_model="nomic-embed-text", temperature=0.3,
        ollama_host="http://localhost:11434", viva_duration_minutes=30, max_questions=8, max_questions_explicit=True,
        max_followup_depth=1, session_retention_days=7, max_files=max_files, test_file_quota_pct=10,
        github_token=None, map_reduce_batch_size=map_reduce_batch_size,
        max_reduce_context_tokens=max_reduce_context_tokens, line_window_size=60,
        line_window_overlap=15, vector_db_path="./data/chroma", top_k_retrieval=5, max_retrieval_distance=None,
        session_db_path="./data/viva.db", avg_time_per_category_seconds=180,
        question_similarity_threshold=0.90,
        eval_flush_timeout_seconds=60,
        report_max_items_per_section=10,
        voice_enabled=False, stt_model_size="base", tts_voice="en_US-lessac-medium",
        voice_cache_dir="./data/voice_models", voice_max_answer_seconds=120,
        voice_silence_timeout_seconds=2.5,
        max_concurrent_sessions=5,
    )


def _stub_clone_from_fixture(fixture_name: str):
    def _stub(repo_url, dest_dir, branch=None, github_token=None):
        shutil.copytree(FIXTURES_DIR / fixture_name, dest_dir)
        return ClonedRepo(
            repo_url=repo_url, repo_slug="fixture/" + fixture_name, branch=branch or "main",
            commit_sha="fixture0000", local_path=dest_dir,
        )

    return _stub



# -- ensure_grammars ---------------------------------------------------------


def _patch_pack(mocker, cached, download=None, get_parser=None):
    """Fake the pack. By default `download` behaves like a working one: it
    puts what it was asked for into the cache that `downloaded_languages`
    reports. Pass `download` to fail, or to return without fetching."""
    cache = list(cached)
    mocker.patch.object(grammars_module, "downloaded_languages", side_effect=lambda: list(cache))

    def fetch(names):
        cache.extend(names)
        return len(names)

    dl = mocker.patch.object(grammars_module, "download", side_effect=download or fetch)
    gp = mocker.patch.object(grammars_module, "get_parser", side_effect=get_parser or DownloadError("offline"))
    return dl, gp


def test_nothing_needed_makes_no_calls(mocker):
    dl, gp = _patch_pack(mocker, cached=[])
    assert ensure_grammars([]) == frozenset()
    dl.assert_not_called()
    gp.assert_not_called()


def test_everything_cached_makes_no_download_call(mocker):
    dl, gp = _patch_pack(mocker, cached=["java", "python"])
    assert ensure_grammars(["java", "python"]) == frozenset()
    dl.assert_not_called()
    gp.assert_not_called()


def test_only_missing_languages_are_downloaded_in_one_call(mocker):
    dl, _ = _patch_pack(mocker, cached=["python"])
    assert ensure_grammars(["python", "java", "go"]) == frozenset()
    dl.assert_called_once_with(["go", "java"])


def test_failed_download_marks_missing_languages_unavailable(mocker):
    def boom(names):
        raise DownloadError("Failed to fetch manifest: unexpected end of file")

    _patch_pack(mocker, cached=["python"], download=boom)
    assert ensure_grammars(["python", "java", "go"]) == frozenset({"java", "go"})


def test_failed_download_logs_one_warning_without_a_traceback(mocker, caplog):
    def boom(names):
        raise DownloadError("Failed to fetch manifest: unexpected end of file")

    _patch_pack(mocker, cached=[], download=boom)
    with caplog.at_level(logging.WARNING, logger=grammars_module.logger.name):
        ensure_grammars(["java", "go", "rust"])

    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].exc_info is None
    text = warnings[0].getMessage()
    assert "go, java, rust" in text
    assert "unexpected end of file" in text


def test_a_package_that_bundles_its_grammars_marks_nothing_unavailable(mocker):
    # download() fails, but get_parser succeeds for every language (a package
    # version that ships its grammars needs no network).
    def boom(names):
        raise DownloadError("offline")

    _patch_pack(mocker, cached=[], download=boom, get_parser=lambda name: object())
    assert ensure_grammars(["python", "java"]) == frozenset()


def test_probing_stops_after_the_first_download_error(mocker):
    def boom(names):
        raise DownloadError("offline")

    _, gp = _patch_pack(mocker, cached=[], download=boom)
    result = ensure_grammars(["c", "go", "java", "rust"])

    assert result == frozenset({"c", "go", "java", "rust"})
    assert gp.call_count == 1


def test_an_unrelated_probe_error_does_not_stop_probing(mocker):
    def boom(names):
        raise DownloadError("offline")

    def parser(name):
        if name == "c":
            raise ValueError("no such language")
        if name == "go":
            return object()
        raise DownloadError("offline")

    _, gp = _patch_pack(mocker, cached=[], download=boom, get_parser=parser)
    assert ensure_grammars(["c", "go", "java"]) == frozenset({"c", "java"})
    assert gp.call_count == 3


# -- languages ---------------------------------------------------------------


def test_supported_language_keys_match_the_language_map():
    keys = supported_language_keys()
    assert keys == sorted({key for key, _ in _LANGUAGE_MAP.values()})
    assert {"python", "java", "tsx", "csharp"} <= set(keys)


# -- analyze_file ------------------------------------------------------------


def test_unavailable_language_falls_back_without_touching_the_grammar(mocker):
    get_parser = mocker.patch.object(extract_module, "get_parser")
    result = analyze_file(
        "A.java", "class A { void f() {} }\n", "m", WINDOW, OVERLAP,
        unavailable_languages=frozenset({"java"}),
    )

    get_parser.assert_not_called()
    assert result.parse_method == "line_window"
    assert result.grammar_unavailable is True
    assert result.parse_error is None
    assert result.language == "java"
    assert result.raw_windows


def test_download_error_in_a_file_is_not_a_parse_failure(mocker, caplog):
    mocker.patch.object(extract_module, "get_parser", side_effect=DownloadError("offline"))
    with caplog.at_level(logging.WARNING, logger=extract_module.logger.name):
        result = analyze_file("A.java", "class A { void f() {} }\n", "m", WINDOW, OVERLAP)

    assert result.parse_method == "line_window"
    assert result.grammar_unavailable is True
    assert result.parse_error is None
    # No traceback per file (the run logs the cause once).
    assert not [r for r in caplog.records if r.exc_info]


def test_a_real_parse_error_is_still_a_parse_failure(mocker):
    mocker.patch.object(extract_module, "_extract_ast_units", side_effect=RuntimeError("bad"))
    result = analyze_file("a.py", "def f(): pass\n", "m", WINDOW, OVERLAP)

    assert result.parse_error == "bad"
    assert result.grammar_unavailable is False


def test_an_available_language_still_parses(mocker):
    result = analyze_file(
        "a.py", "def f():\n    return 1\n", "m", WINDOW, OVERLAP,
        unavailable_languages=frozenset({"java"}),
    )
    assert result.parse_method == "ast"
    assert result.grammar_unavailable is False


# -- stats -------------------------------------------------------------------


def _fa(language, *, grammar_unavailable=False, parse_error=None):
    return FileAnalysis(
        path="x", module="m", language=language, parse_method="line_window",
        raw_windows=["x"], parse_error=parse_error, grammar_unavailable=grammar_unavailable,
    )


def test_stats_count_grammar_fallbacks_apart_from_parse_failures():
    stats = AnalysisStats()
    stats.record(_fa("java", grammar_unavailable=True))
    stats.record(_fa("java", grammar_unavailable=True))
    stats.record(_fa("python", parse_error="bad"))

    assert stats.grammar_unavailable_by_language == {"java": 2}
    assert stats.parse_failures_by_language == {"python": 1}
    assert stats.line_window_fallback == 3


def test_grammar_note_names_the_count_and_languages():
    stats = AnalysisStats()
    assert stats.grammar_note() is None
    stats.record(_fa("java", grammar_unavailable=True))
    assert stats.grammar_note() == (
        "1 file(s) used line-window extraction because the tree-sitter grammar "
        "for java could not be downloaded"
    )
    stats.record(_fa("go", grammar_unavailable=True))
    stats.record(_fa("go", grammar_unavailable=True))
    assert stats.grammar_note() == (
        "3 file(s) used line-window extraction because the tree-sitter grammar "
        "for go, java could not be downloaded"
    )


def test_a_profile_saved_before_this_field_still_loads(tmp_path, mocker):
    mocker.patch.object(ingest_pkg, "clone_repo", _stub_clone_from_fixture("py_small"))
    ingest_result = ingest_repo("https://github.com/fixture/py-small", _config(), work_dir=tmp_path / "clone")
    result = analyze_repo(ingest_result, _config(max_reduce_context_tokens=100_000), _FakeLLMClient())
    data = ProjectProfile.build(ingest_result, result).to_dict()
    del data["analysis_stats"]["grammar_unavailable_by_language"]

    restored = ProjectProfile.from_dict(data)
    assert restored.analysis_stats.grammar_unavailable_by_language == {}


# -- analyze_repo ------------------------------------------------------------


def _ingest(tmp_path, mocker):
    mocker.patch.object(ingest_pkg, "clone_repo", _stub_clone_from_fixture("py_small"))
    return ingest_repo("https://github.com/fixture/py-small", _config(), work_dir=tmp_path / "clone")


def test_analyze_repo_asks_for_the_grammars_it_needs_once(tmp_path, mocker):
    ingest_result = _ingest(tmp_path, mocker)
    spy = mocker.patch.object(analyzer_pkg, "ensure_grammars", return_value=frozenset())

    analyze_repo(ingest_result, _config(max_reduce_context_tokens=100_000), _FakeLLMClient())

    spy.assert_called_once()
    assert set(spy.call_args.args[0]) == {"python"}


def test_unavailable_grammar_from_preflight_falls_back_and_is_counted(tmp_path, mocker):
    ingest_result = _ingest(tmp_path, mocker)
    mocker.patch.object(analyzer_pkg, "ensure_grammars", return_value=frozenset({"python"}))
    get_parser = mocker.patch.object(extract_module, "get_parser")

    result = analyze_repo(ingest_result, _config(max_reduce_context_tokens=100_000), _FakeLLMClient())

    get_parser.assert_not_called()
    stats = result.analysis_stats
    assert stats.ast_parsed == 0
    assert stats.grammar_unavailable_by_language == {"python": 9}
    assert stats.parse_failures_by_language == {}
    assert stats.grammar_note() is not None


def test_the_unavailable_set_does_not_carry_over_to_the_next_run(tmp_path, mocker):
    ingest_result = _ingest(tmp_path, mocker)
    mocker.patch.object(
        analyzer_pkg, "ensure_grammars", side_effect=[frozenset({"python"}), frozenset()]
    )
    config = _config(max_reduce_context_tokens=100_000)

    first = analyze_repo(ingest_result, config, _FakeLLMClient())
    second = analyze_repo(ingest_result, config, _FakeLLMClient())

    assert first.analysis_stats.ast_parsed == 0
    assert second.analysis_stats.ast_parsed == 5
    assert second.analysis_stats.grammar_unavailable_by_language == {}


def test_a_grammar_lost_mid_run_is_tried_once_then_skipped(tmp_path, mocker, caplog):
    ingest_result = _ingest(tmp_path, mocker)
    mocker.patch.object(analyzer_pkg, "ensure_grammars", return_value=frozenset())
    get_parser = mocker.patch.object(extract_module, "get_parser", side_effect=DownloadError("gone"))

    with caplog.at_level(logging.WARNING, logger=analyzer_pkg.logger.name):
        result = analyze_repo(ingest_result, _config(max_reduce_context_tokens=100_000), _FakeLLMClient())

    assert get_parser.call_count == 1
    assert result.analysis_stats.grammar_unavailable_by_language == {"python": 9}
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].exc_info is None


def test_files_outside_the_allowlist_do_not_trigger_a_download(tmp_path, mocker):
    ingest_result = _ingest(tmp_path, mocker)
    spy = mocker.patch.object(analyzer_pkg, "ensure_grammars", return_value=frozenset())
    analyze_repo(ingest_result, _config(max_reduce_context_tokens=100_000), _FakeLLMClient())
    # README.md and pyproject.toml are in the sample but need no grammar.
    assert "markdown" not in set(spy.call_args.args[0])
    assert None not in set(spy.call_args.args[0])


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    """None of these tests may reach the real grammar download."""
    monkeypatch.setattr(grammars_module, "download", lambda names: len(names), raising=False)


# -- download() that returns normally without fetching (seen on pack 1.15.8) --


def test_a_download_that_returns_without_fetching_is_not_trusted(mocker, caplog):
    # tree-sitter-language-pack 1.15.8: download() returned 2 with the network
    # down and nothing in the cache. The preflight must not take that as
    # success.
    dl, gp = _patch_pack(mocker, cached=[], download=lambda names: len(names))
    with caplog.at_level(logging.WARNING, logger=grammars_module.logger.name):
        result = ensure_grammars(["java", "python"])

    dl.assert_called_once_with(["java", "python"])
    assert result == frozenset({"java", "python"})
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "java, python" in warnings[0].getMessage()
    assert warnings[0].exc_info is None


def test_a_package_that_does_not_list_what_it_downloaded_still_works(mocker, caplog):
    # download() returns normally and downloaded_languages() keeps saying
    # nothing is cached, but the grammars do load: nothing is unavailable and
    # nothing is logged.
    _patch_pack(mocker, cached=[], download=lambda names: len(names), get_parser=lambda name: object())
    with caplog.at_level(logging.WARNING, logger=grammars_module.logger.name):
        assert ensure_grammars(["java"]) == frozenset()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
