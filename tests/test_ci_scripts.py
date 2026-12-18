"""Tests for the Docker CI helper scripts (Phase 24, docs/system-design/
29-phase-24-docker-ci-job-design.md).

`scripts/` is not a package, so the scripts are loaded by path. The
inputs are shaped like real `docker compose config --format json` output
(captured from compose v5 against this repo's docker-compose.yml), so the
checks are exercised against realistic data without needing Docker.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered before executing: @dataclass looks its module up in
    # sys.modules while the class body runs.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


compose_check = _load("check_compose_config")
image_check = _load("check_image_assets")


def _good_config() -> dict:
    return {
        "services": {
            "viva": {
                "environment": {
                    "EMBEDDING_MODEL": "nomic-embed-text",
                    "GITHUB_TOKEN": "",
                    "LLM_MODEL": "gemma4:e4b",
                    "MAX_CONCURRENT_SESSIONS": "5",
                    "OLLAMA_HOST": "http://host.docker.internal:11434",
                },
                "ports": [
                    {
                        "mode": "ingress",
                        "host_ip": "127.0.0.1",
                        "target": 8000,
                        "published": "8000",
                        "protocol": "tcp",
                    }
                ],
                "extra_hosts": ["host.docker.internal=host-gateway"],
                "volumes": [
                    {"type": "bind", "source": "/x/data", "target": "/app/data"},
                    {"type": "bind", "source": "/x/logs", "target": "/app/logs"},
                ],
            }
        }
    }


def test_good_compose_config_has_no_problems() -> None:
    assert compose_check.check_config(_good_config()) == []


def test_native_ollama_host_leaking_into_the_container_is_caught() -> None:
    config = _good_config()
    config["services"]["viva"]["environment"]["OLLAMA_HOST"] = "http://localhost:11434"
    problems = compose_check.check_config(config)
    assert len(problems) == 1
    assert "OLLAMA_HOST" in problems[0]


def test_port_published_on_all_interfaces_is_caught() -> None:
    config = _good_config()
    del config["services"]["viva"]["ports"][0]["host_ip"]
    problems = compose_check.check_config(config)
    assert len(problems) == 1
    assert "127.0.0.1" in problems[0]


def test_unpublished_port_is_caught() -> None:
    config = _good_config()
    config["services"]["viva"]["ports"] = []
    assert any("not published" in p for p in compose_check.check_config(config))


def test_missing_volume_is_caught() -> None:
    config = _good_config()
    config["services"]["viva"]["volumes"].pop()
    problems = compose_check.check_config(config)
    assert any("/app/logs" in p for p in problems)


def test_a_volume_over_the_baked_grammar_cache_is_caught() -> None:
    # Phase 34 (docs/system-design/39-phase-34-drop-grammar-cache-volume-
    # design.md): a non-empty volume at the cache path hides the grammars the
    # image baked in.
    config = _good_config()
    config["services"]["viva"]["volumes"].append(
        {
            "type": "volume",
            "source": "tree_sitter_cache",
            "target": "/home/viva/.cache/tree-sitter-language-pack",
        }
    )
    problems = compose_check.check_config(config)
    assert len(problems) == 1
    assert "hides the grammars baked into the image" in problems[0]


def test_missing_host_gateway_mapping_is_caught() -> None:
    config = _good_config()
    del config["services"]["viva"]["extra_hosts"]
    problems = compose_check.check_config(config)
    assert len(problems) == 1
    assert "host.docker.internal" in problems[0]


def test_missing_logs_mount_is_caught() -> None:
    config = _good_config()
    config["services"]["viva"]["volumes"] = [
        v for v in config["services"]["viva"]["volumes"] if v["target"] != "/app/logs"
    ]

    problems = compose_check.check_config(config)

    assert len(problems) == 1 and "/app/logs" in problems[0]


def test_missing_service_is_caught() -> None:
    assert compose_check.check_config({"services": {}}) == [
        "no 'viva' service in the resolved config"
    ]


def test_compose_main_never_echoes_its_input(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "ghp_not_a_real_token"
    config = _good_config()
    config["services"]["viva"]["environment"]["GITHUB_TOKEN"] = secret
    config["services"]["viva"]["environment"]["OLLAMA_HOST"] = "http://localhost:1"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(config)))
    assert compose_check.main() == 1
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err


def test_compose_main_on_garbage_input_fails_without_echoing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("GITHUB_TOKEN=ghp_secret not json"))
    assert compose_check.main() == 2
    captured = capsys.readouterr()
    assert "ghp_secret" not in captured.out + captured.err


def _make_package(root: Path, *, drop: str | None = None) -> Path:
    installed = root / "site-packages" / "viva"
    (installed / "web" / "static").mkdir(parents=True)
    (installed / "analyzer" / "queries").mkdir(parents=True)
    for name in image_check.STATIC_FILES:
        (installed / "web" / "static" / name).write_text("x")
    for name in ("python.scm", "java.scm"):
        (installed / "analyzer" / "queries" / name).write_text("x")
    if drop:
        (installed / drop).unlink()
    return installed


def _make_source_queries(root: Path) -> Path:
    queries = root / "src" / "viva" / "analyzer" / "queries"
    queries.mkdir(parents=True)
    for name in ("python.scm", "java.scm"):
        (queries / name).write_text("x")
    return queries


def test_complete_installed_package_has_no_problems(tmp_path: Path) -> None:
    installed = _make_package(tmp_path)
    assert image_check.find_problems(installed, _make_source_queries(tmp_path)) == []


def test_missing_static_file_is_caught(tmp_path: Path) -> None:
    installed = _make_package(tmp_path, drop="web/static/app.js")
    problems = image_check.find_problems(installed, _make_source_queries(tmp_path))
    assert problems == ["missing viva/web/static/app.js in the installed package"]


def test_missing_query_file_is_caught(tmp_path: Path) -> None:
    installed = _make_package(tmp_path, drop="analyzer/queries/java.scm")
    problems = image_check.find_problems(installed, _make_source_queries(tmp_path))
    assert problems == ["missing viva/analyzer/queries/java.scm in the installed package"]


def test_new_source_query_file_is_covered_automatically(tmp_path: Path) -> None:
    installed = _make_package(tmp_path)
    queries = _make_source_queries(tmp_path)
    (queries / "rust.scm").write_text("x")
    problems = image_check.find_problems(installed, queries)
    assert problems == ["missing viva/analyzer/queries/rust.scm in the installed package"]


def test_source_tree_install_is_caught(tmp_path: Path) -> None:
    installed = tmp_path / "app" / "src" / "viva"
    (installed / "web" / "static").mkdir(parents=True)
    (installed / "analyzer" / "queries").mkdir(parents=True)
    problems = image_check.find_problems(installed, _make_source_queries(tmp_path))
    assert any("not from site-packages" in p for p in problems)


def test_empty_source_queries_dir_does_not_pass_vacuously(tmp_path: Path) -> None:
    installed = _make_package(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    problems = image_check.find_problems(installed, empty)
    assert any("vacuously" in p for p in problems)


def test_real_source_tree_has_query_files_for_the_check_to_compare() -> None:
    queries = Path(__file__).resolve().parent.parent / "src" / "viva" / "analyzer" / "queries"
    assert list(queries.glob("*.scm")), "the CI image check compares against these files"


# -- scripts/smoke_container.py (Phase 25) ---------------------------------

smoke = _load("smoke_container")


def test_extract_token_from_a_real_startup_log() -> None:
    log = (
        "Starting viva room on http://0.0.0.0:8000\n"
        "Binding to a non-loopback address -- an access token is required for every \n"
        "/api/* request.\n"
        "Token: ZBPa48LcL6HsDrehvgBETtwL74GCgmXg\n"
        "Append ?token=ZBPa48LcL6HsDrehvgBETtwL74GCgmXg to the URL, or send it as the \n"
    )
    assert smoke.extract_token(log) == "ZBPa48LcL6HsDrehvgBETtwL74GCgmXg"


def test_extract_token_returns_none_without_a_token_line() -> None:
    assert smoke.extract_token("INFO: Uvicorn running on http://0.0.0.0:8000\n") is None


def test_redact_masks_the_token_everywhere() -> None:
    text = "Token: abc123\nAppend ?token=abc123 to the URL\nstray abc123"
    redacted = smoke.redact(text, "abc123")
    assert "abc123" not in redacted
    assert "Token: ***" in redacted


def test_check_log_flags_tracebacks_and_permission_errors() -> None:
    assert smoke.check_log("INFO: fine\n") == []
    assert len(smoke.check_log("Traceback (most recent call last):\n")) == 1
    assert any("PermissionError" in p for p in smoke.check_log("PermissionError: [Errno 13] x"))


@contextlib.contextmanager
def _running_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bind_host: str):
    """A real viva web app on a real socket, with no Ollama anywhere.

    `bind_host` is what viva is told it is bound to (a non-loopback value
    makes it require a token, as in the container); the socket itself
    always listens on 127.0.0.1.
    """
    import socket
    import threading
    import time

    import uvicorn

    from viva.config import Config
    from viva.web.app import create_app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_MODEL", "gemma4:e4b")
    monkeypatch.setenv("SESSION_DB_PATH", str(tmp_path / "viva.db"))
    monkeypatch.setenv("VECTOR_DB_PATH", str(tmp_path / "chroma"))
    app = create_app(Config.load(), host=bind_host)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started
    try:
        yield f"http://127.0.0.1:{port}", app.state.viva_token
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with _running_app(tmp_path, monkeypatch, "0.0.0.0") as running:
        yield running


def test_http_checks_pass_against_the_real_app(served) -> None:
    base_url, token = served
    assert smoke.run_http_checks(base_url, token) == []


def test_http_checks_fail_when_the_token_is_wrong(served) -> None:
    base_url, token = served
    problems = smoke.run_http_checks(base_url, "not-the-real-token")
    assert any("did not embed the token" in p for p in problems)
    assert any("with the token returned 401" in p for p in problems)
    assert all("not-the-real-token" not in p for p in problems)
    assert all(token not in p for p in problems)


def test_parse_server_users_ignores_blank_lines() -> None:
    assert smoke.parse_server_users("viva\n\n") == ["viva"]
    assert smoke.parse_server_users("") == []
    assert smoke.parse_server_users("root\nviva\n") == ["root", "viva"]


def test_http_checks_notice_a_server_that_does_not_require_a_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A loopback bind has no token; if the container ever did that, /api/*
    would be open to anything that can reach the port, and the check must fail."""
    with _running_app(tmp_path, monkeypatch, "127.0.0.1") as (base_url, _):
        problems = smoke.run_http_checks(base_url, "some-token")
    assert any("without a token returned 200, expected 401" in p for p in problems)


# -- scripts/summarize_retrieval_log.py (Phase 26) --------------------------

summarize = _load("summarize_retrieval_log")

_SAMPLE_LOG = """\
2026-10-16 10:00:01 INFO viva.questiongen.retrieval: Retrieval for category=error_handling architecture_topic=None target_module=src target_file=None: 20 candidate(s) fetched, 18 after test-path filter, 5 after relevance filter (distances: min=0.412 max=0.801)
2026-10-16 10:01:01 INFO viva.questiongen.retrieval: Retrieval for category=error_handling architecture_topic=None target_module=core target_file=a.py: 20 candidate(s) fetched, 17 after test-path filter, 0 after relevance filter (distances: min=n/a max=n/a)
2026-10-16 10:02:01 INFO viva.questiongen.retrieval: Retrieval for category=testing_strategy architecture_topic=None target_module=tests target_file=None: 3 candidate(s) fetched, 0 after test-path filter, 0 after relevance filter (distances: min=n/a max=n/a)
2026-10-16 10:03:01 INFO viva.orchestrator: Replenished plan for session s1: 6 -> 12 questions
2026-10-16 10:04:01 INFO viva.questiongen.retrieval: Retrieval for category=error_handling architecture_topic=None target_module=src target_file=None: 20 candidate(s) fetched, 18 after test-path filter, 4 after relevance filter (distances: min=0.500 max=0.700)
"""


def test_retrieval_log_lines_are_grouped_per_category():
    stats = summarize.parse(_SAMPLE_LOG.splitlines())

    errors = stats["error_handling"]
    assert errors.retrievals == 3
    assert errors.empty == 1
    assert errors.emptied_by_distance_filter == 1  # candidates existed, none close enough
    assert errors.best == [0.412, 0.5]
    assert errors.worst == [0.801, 0.7]

    testing = stats["testing_strategy"]
    assert testing.retrievals == 1
    assert testing.empty == 1
    assert testing.emptied_by_distance_filter == 0  # the test-path filter emptied it, not distance


def test_unrelated_lines_are_ignored():
    assert summarize.parse(["INFO viva.orchestrator: nothing to see", ""]) == {}


def test_render_shows_each_category_and_handles_a_category_with_no_kept_chunks():
    text = summarize.render(summarize.parse(_SAMPLE_LOG.splitlines()))

    assert "error_handling" in text and "testing_strategy" in text
    assert "0.412" in text  # smallest best distance for error_handling
    assert "0.801" in text  # largest worst distance
    assert "n/a" in text    # testing_strategy never kept a chunk


def test_render_with_nothing_to_report_says_so():
    assert "No 'Retrieval for category=...' lines found." in summarize.render({})


def test_summarizer_reads_the_real_log_line_format():
    """Guards against retrieval.py's log message drifting from this regex:
    the line the real code emits must still parse."""
    import logging

    from viva.questiongen import retrieval

    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Capture()
    retrieval.logger.addHandler(handler)
    previous = retrieval.logger.level
    retrieval.logger.setLevel(logging.INFO)
    try:
        retrieval.logger.info(
            "Retrieval for category=%s architecture_topic=%s target_module=%s target_file=%s: "
            "%d candidate(s) fetched, %d after test-path filter, %d after relevance filter "
            "(distances: min=%s max=%s)",
            "error_handling", None, "src", None, 20, 18, 5, "0.412", "0.801",
        )
    finally:
        retrieval.logger.removeHandler(handler)
        retrieval.logger.setLevel(previous)
    assert summarize.parse(records)["error_handling"].retrievals == 1


# -- scripts/question_similarity.py (Phase 27) -------------------------------

qsim = _load("question_similarity")


def _fake_embed(texts):
    # q_a and q_b point the same way, q_c is orthogonal.
    table = {"first about retries": [1.0, 0.0], "same about retries": [1.0, 0.1], "unrelated storage": [0.0, 1.0]}
    return [table[t] for t in texts]


def test_pairwise_sorts_by_cosine_and_includes_word_overlap():
    rows = qsim.pairwise(
        {"a": "first about retries", "b": "same about retries", "c": "unrelated storage"}, _fake_embed
    )

    assert [(r[0], r[1]) for r in rows] == [("a", "b"), ("b", "c"), ("a", "c")]
    assert rows[0][2] > 0.99          # cosine of near-parallel vectors
    assert 0.0 < rows[0][3] < 1.0     # word overlap of the two retries questions
    assert rows[-1][2] == 0.0         # orthogonal


def test_cosine_of_a_zero_vector_is_zero():
    assert qsim.cosine([0.0, 0.0], [1.0, 1.0]) == 0.0


def test_render_marks_the_layer_that_flags_each_pair():
    rows = [("a", "b", 0.95, 0.9), ("b", "c", 0.92, 0.2), ("a", "c", 0.5, 0.1)]

    text = qsim.render(rows, threshold=0.90)
    by_pair = {line.split()[0] + line.split()[1] + line.split()[2]: line for line in text.splitlines() if line.startswith(("a /", "b /"))}

    assert by_pair["a/b"].rstrip().endswith("embedding, word overlap")
    assert by_pair["b/c"].rstrip().endswith("embedding")
    assert not by_pair["b/c"].rstrip().endswith("word overlap")
    assert by_pair["a/c"].rstrip().endswith("-")


def test_render_with_no_pairs_says_so():
    assert "nothing to compare" in qsim.render([], threshold=0.9)


def test_render_limits_the_listing_and_says_how_many_were_hidden():
    rows = [(f"a{i}", f"b{i}", 0.5, 0.0) for i in range(30)]

    assert "5 lower pairs not shown" in qsim.render(rows, threshold=0.9, limit=25)


# -- Phase 32: baked tree-sitter grammars ------------------------------------


def _loader(failing: set[str]):
    def get_parser(language: str) -> object:
        if language in failing:
            raise RuntimeError("Download error: offline")
        return object()

    return get_parser


def test_grammar_check_passes_when_every_language_loads() -> None:
    assert image_check.find_grammar_problems(["java", "python"], _loader(set()), "/cache") == []


def test_grammar_check_names_each_language_that_fails() -> None:
    problems = image_check.find_grammar_problems(["go", "java", "python"], _loader({"go", "java"}), "/cache")
    assert len(problems) == 2
    assert problems[0].startswith("no usable tree-sitter grammar for go in the image")
    assert problems[1].startswith("no usable tree-sitter grammar for java in the image")
    # Says where it looked and why, so a failed CI step explains itself.
    assert "/cache" in problems[0]
    assert "offline" in problems[0]


def test_grammar_check_does_not_pass_vacuously() -> None:
    problems = image_check.find_grammar_problems([], _loader(set()), "/cache")
    assert any("vacuously" in p for p in problems)


def test_dockerfile_bakes_the_grammars_for_the_runtime_user() -> None:
    dockerfile = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text(encoding="utf-8")
    # The list comes from the allowlist (so the image cannot drift from it),
    # the cache is the runtime user's, and it is owned by that user.
    assert "supported_language_keys" in dockerfile
    assert "HOME=/home/viva" in dockerfile
    assert "chown -R viva:viva /home/viva/.cache" in dockerfile


# -- Phase 34: no grammar cache volume ----------------------------------------

_ROOT = Path(__file__).resolve().parent.parent


def test_compose_file_declares_no_grammar_cache_volume() -> None:
    # Config lines only: the file's own comment explains why, by name.
    lines = (_ROOT / "docker-compose.yml").read_text(encoding="utf-8").splitlines()
    config = "\n".join(line for line in lines if not line.strip().startswith("#"))
    assert "tree_sitter_cache" not in config
    assert ".cache/tree-sitter-language-pack" not in config


def test_entrypoint_leaves_the_baked_grammar_cache_alone() -> None:
    # The image owns it from the build step and nothing mounts over it, so
    # the entrypoint only fixes the two bind-mounted directories.
    entrypoint = (_ROOT / "entrypoint.sh").read_text(encoding="utf-8")
    assert "mkdir -p /app/data /app/logs\n" in entrypoint
    assert "chown -R viva:viva /app/data /app/logs\n" in entrypoint
    assert "/home/viva/.cache" not in entrypoint.replace("# ", "").split("set -e")[1]
