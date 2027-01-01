"""Tests for `viva doctor` (docs/plan.md Phase 20, docs/system-design/
25-phase-20-serve-hardening-onboarding-design.md §25.3).

`ollama.Client` is mocked at the point `cli.doctor()` constructs it
(`viva.cli.ollama.Client`) -- there's no `OllamaClient` wrapper instance
to reach into here (unlike test_llm_client.py's `c._client = MagicMock()`
pattern), since `doctor()` builds a raw `ollama.Client` inline for a
single reachability probe, deliberately not the LLM-call abstraction.
"""
from __future__ import annotations

from types import SimpleNamespace

from typer.testing import CliRunner

from viva.cli import app

runner = CliRunner()


def _env(monkeypatch, llm_model="gemma4:e4b", embedding_model="nomic-embed-text"):
    monkeypatch.setenv("LLM_MODEL", llm_model)
    monkeypatch.setenv("EMBEDDING_MODEL", embedding_model)


def _fake_list_response(*model_tags: str) -> SimpleNamespace:
    return SimpleNamespace(models=[SimpleNamespace(model=tag) for tag in model_tags])


def test_doctor_reports_config_error_and_exits_2(mocker, monkeypatch):
    # LLM_MODEL deliberately not set -- mirrors every other command's
    # existing ConfigError handling (cleanup, start, ...), not a new
    # message of doctor's own.
    monkeypatch.delenv("LLM_MODEL", raising=False)
    # A real .env file on the machine running this test (e.g. a dev
    # checkout with .env.example copied to .env, per the README) would
    # otherwise refill LLM_MODEL right back in -- load_dotenv() doesn't
    # override an explicitly-set env var, but monkeypatch.delenv leaves
    # it *unset*, which is exactly what load_dotenv fills in from disk.
    # Caught by a real run on real dev hardware, not by this sandbox
    # (no .env file here to expose it) -- same fix
    # test_cli_cleanup.py::test_cleanup_missing_llm_model_exits_2 and
    # test_cli_session.py::test_start_missing_config_exits_2 already
    # apply for this exact reason.
    mocker.patch("viva.config.load_dotenv")

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 2
    assert "Configuration error" in result.stdout


def test_doctor_all_checks_pass_exits_0(monkeypatch, mocker):
    _env(monkeypatch)
    fake_client = mocker.MagicMock()
    fake_client.list.return_value = _fake_list_response("gemma4:e4b", "nomic-embed-text")
    mocker.patch("viva.cli.ollama.Client", return_value=fake_client)

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0
    assert "Configuration loaded" in result.stdout
    assert "Ollama reachable" in result.stdout
    assert "LLM_MODEL 'gemma4:e4b' is pulled" in result.stdout
    assert "EMBEDDING_MODEL 'nomic-embed-text' is pulled" in result.stdout


def test_doctor_missing_model_exits_1(monkeypatch, mocker):
    _env(monkeypatch)
    fake_client = mocker.MagicMock()
    # LLM_MODEL pulled, EMBEDDING_MODEL isn't.
    fake_client.list.return_value = _fake_list_response("gemma4:e4b")
    mocker.patch("viva.cli.ollama.Client", return_value=fake_client)

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert "LLM_MODEL 'gemma4:e4b' is pulled" in result.stdout
    assert "EMBEDDING_MODEL 'nomic-embed-text' is not pulled" in result.stdout
    assert "ollama pull nomic-embed-text" in result.stdout


def test_doctor_connection_refused_exits_1(monkeypatch, mocker):
    # "Ollama not running at all" -- the common case. ollama's own code
    # wraps this as a plain builtin ConnectionError with a friendly
    # message, confirmed directly (design doc §25.3), not assumed.
    _env(monkeypatch)
    mocker.patch(
        "viva.cli.ollama.Client",
        side_effect=ConnectionError(
            "Failed to connect to Ollama. Please check that Ollama is "
            "downloaded, running and accessible."
        ),
    )

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert "Ollama not reachable" in result.stdout
    assert "could not check" in result.stdout


def test_doctor_connection_timeout_exits_1(monkeypatch, mocker):
    # The specific gap design doc §25.3 exists to close: a genuine
    # network timeout raises a *different*, unwrapped exception type
    # than a refused connection (confirmed directly against a real
    # client: httpx.ConnectTimeout, not ConnectionError). A test that
    # only covers test_doctor_connection_refused_exits_1 above would
    # miss this entirely -- doctor() must catch bare Exception around
    # the reachability call, not just ConnectionError, or this case
    # produces an unhandled traceback instead of a clean report.
    _env(monkeypatch)

    class _TimeoutShapedError(Exception):
        """Stands in for httpx.ConnectTimeout without importing httpx
        here -- what matters for this test is that it's an Exception
        subclass that ISN'T ConnectionError, exercising the bare-except
        path rather than the narrower one."""

    mocker.patch(
        "viva.cli.ollama.Client", side_effect=_TimeoutShapedError("timed out")
    )

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert "Ollama not reachable" in result.stdout


# docs/system-design/27-phase-22-container-resumption-and-planning-split-
# design.md §27.13: Ollama's list endpoint always reports tagged names
# ("nomic-embed-text:latest"), and Ollama itself treats a bare name as
# ":latest". The shipped default EMBEDDING_MODEL is the bare name, and the
# fixture in test_doctor_all_checks_pass_exits_0 above listed it bare too,
# which real Ollama never does, so doctor's exact-match check looked fine
# in tests and reported a false "not pulled" on real hardware.

def test_doctor_bare_model_name_matches_latest_tag(monkeypatch, mocker):
    _env(monkeypatch)  # EMBEDDING_MODEL is the bare "nomic-embed-text"
    fake_client = mocker.MagicMock()
    fake_client.list.return_value = _fake_list_response("gemma4:e4b", "nomic-embed-text:latest")
    mocker.patch("viva.cli.ollama.Client", return_value=fake_client)

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0
    assert "EMBEDDING_MODEL 'nomic-embed-text' is pulled" in result.stdout


def test_doctor_bare_namespaced_model_name_matches_latest_tag(monkeypatch, mocker):
    _env(monkeypatch, embedding_model="someone/embedder")
    fake_client = mocker.MagicMock()
    fake_client.list.return_value = _fake_list_response("gemma4:e4b", "someone/embedder:latest")
    mocker.patch("viva.cli.ollama.Client", return_value=fake_client)

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0


def test_doctor_bare_name_does_not_match_a_different_tag(monkeypatch, mocker):
    # Only :v1.5 is pulled; a bare name means :latest, so this must still
    # report "not pulled" rather than matching on the name alone.
    _env(monkeypatch)
    fake_client = mocker.MagicMock()
    fake_client.list.return_value = _fake_list_response("gemma4:e4b", "nomic-embed-text:v1.5")
    mocker.patch("viva.cli.ollama.Client", return_value=fake_client)

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert "EMBEDDING_MODEL 'nomic-embed-text' is not pulled" in result.stdout


# --- Phase 37 F2: doctor says where OLLAMA_HOST came from ---


def test_doctor_says_the_host_is_the_builtin_default(monkeypatch, mocker, tmp_path):
    _env(monkeypatch)
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    monkeypatch.chdir(tmp_path)  # no .env here
    mocker.patch(
        "viva.cli.ollama.Client",
        return_value=SimpleNamespace(list=lambda: _fake_list_response("gemma4:e4b", "nomic-embed-text")),
    )

    result = runner.invoke(app, ["doctor"])

    assert "OLLAMA_HOST is http://127.0.0.1:11434 (built-in default)" in result.stdout


def test_doctor_says_the_host_came_from_the_process_environment(monkeypatch, mocker, tmp_path):
    _env(monkeypatch)
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:11434")
    monkeypatch.chdir(tmp_path)
    mocker.patch(
        "viva.cli.ollama.Client",
        return_value=SimpleNamespace(list=lambda: _fake_list_response("gemma4:e4b", "nomic-embed-text")),
    )

    result = runner.invoke(app, ["doctor"])

    assert "OLLAMA_HOST is http://127.0.0.1:11434 (process environment)" in result.stdout
    assert "ignored" not in result.stdout


def test_doctor_warns_when_the_environment_overrides_a_different_dotenv_value(
    monkeypatch, mocker, tmp_path
):
    _env(monkeypatch)
    (tmp_path / ".env").write_text("OLLAMA_HOST=http://localhost:11434\n")
    monkeypatch.setenv("OLLAMA_HOST", "127.0.0.1:11434")
    monkeypatch.chdir(tmp_path)
    mocker.patch(
        "viva.cli.ollama.Client",
        return_value=SimpleNamespace(list=lambda: _fake_list_response("gemma4:e4b", "nomic-embed-text")),
    )

    result = runner.invoke(app, ["doctor"])

    out = " ".join(result.stdout.split())
    assert "OLLAMA_HOST is 127.0.0.1:11434 (process environment)" in out
    assert "the .env value 'http://localhost:11434' is ignored" in out
    assert "Windows user or machine variable" in out
    assert result.exit_code == 0  # a warning, not a failure


def test_doctor_does_not_warn_when_env_and_dotenv_name_the_same_host(monkeypatch, mocker, tmp_path):
    _env(monkeypatch)
    (tmp_path / ".env").write_text("OLLAMA_HOST=http://127.0.0.1:11434\n")
    monkeypatch.setenv("OLLAMA_HOST", "127.0.0.1:11434")
    monkeypatch.chdir(tmp_path)
    mocker.patch(
        "viva.cli.ollama.Client",
        return_value=SimpleNamespace(list=lambda: _fake_list_response("gemma4:e4b", "nomic-embed-text")),
    )

    result = runner.invoke(app, ["doctor"])

    assert "OLLAMA_HOST is 127.0.0.1:11434 (process environment)" in " ".join(result.stdout.split())
    assert "ignored" not in result.stdout
