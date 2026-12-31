"""Tests for scripts/diagnose_ollama_host.py (Phase 37, docs/system-design/
42-phase-37-ollama-host-diagnosis-design.md §42.7).

Only the pure parts and the local-socket probe are tested; the timed embedding
calls need a real Ollama and are exercised by running the script. `scripts/`
is not a package, so the script is loaded by path (same as
test_ci_scripts.py).
"""
from __future__ import annotations

import importlib.util
import socket
import sys
from pathlib import Path
from types import ModuleType

import httpx
import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


diag = _load("diagnose_ollama_host")


# --- split_host: how the ollama client reads a host string ---


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("localhost:11434", ("http", "localhost", 11434)),
        ("http://localhost:11434", ("http", "localhost", 11434)),
        ("127.0.0.1:11434", ("http", "127.0.0.1", 11434)),
        ("127.0.0.1", ("http", "127.0.0.1", 11434)),
        ("http://127.0.0.1", ("http", "127.0.0.1", 11434)),
        ("[::1]:11434", ("http", "::1", 11434)),
        ("http://[::1]:8080", ("http", "::1", 8080)),
        ("https://ollama.example.com", ("https", "ollama.example.com", 443)),
        ("http://host.docker.internal:11434/api", ("http", "host.docker.internal", 11434)),
    ],
)
def test_split_host(value, expected):
    parts = diag.split_host(value)

    assert (parts.scheme, parts.host, parts.port) == expected


@pytest.mark.parametrize("value", ["", "   "])
def test_split_host_rejects_an_empty_value(value):
    with pytest.raises(ValueError):
        diag.split_host(value)


def test_url_brackets_an_ipv6_host():
    assert diag.split_host("[::1]:11434").url == "http://[::1]:11434"
    assert diag.split_host("localhost:11434").url == "http://localhost:11434"


# --- resolve_host_layers: process environment > .env > default ---


def test_the_default_applies_when_no_layer_sets_the_host():
    layers = diag.resolve_host_layers(process=None, dotenv=None, user=None, machine=None)

    assert layers.effective == "http://127.0.0.1:11434"
    assert layers.source == "default"
    assert layers.notes == []


def test_dotenv_is_used_when_the_process_has_no_variable():
    layers = diag.resolve_host_layers(
        process=None, dotenv="localhost:11434", user=None, machine=None
    )

    assert (layers.effective, layers.source) == ("localhost:11434", ".env")


def test_the_process_variable_beats_dotenv_and_says_dotenv_is_ignored():
    layers = diag.resolve_host_layers(
        process="127.0.0.1:11434", dotenv="localhost:11434", user=None, machine=None
    )

    assert (layers.effective, layers.source) == ("127.0.0.1:11434", "process environment")
    assert any(".env" in note and "ignored" in note for note in layers.notes)


def test_a_variable_only_in_the_user_scope_is_flagged_as_invisible_to_this_shell():
    # The Phase 37 question: a variable that is set, but not in the
    # environment of the process that runs viva.
    layers = diag.resolve_host_layers(
        process=None, dotenv=None, user="127.0.0.1:11434", machine=None
    )

    assert layers.source == "default"
    assert any("user" in note and "opened before" in note for note in layers.notes)
    assert any("removed" in note for note in layers.notes)


def test_a_machine_scope_variable_is_flagged_the_same_way():
    layers = diag.resolve_host_layers(
        process=None, dotenv="localhost:11434", user=None, machine="0.0.0.0"
    )

    assert any("machine" in note and "opened before" in note for note in layers.notes)


def test_no_invisible_variable_note_when_the_process_has_the_variable():
    layers = diag.resolve_host_layers(
        process="127.0.0.1:11434", dotenv=None, user="127.0.0.1:11434", machine=None
    )

    assert layers.notes == []


def test_a_bind_all_host_is_shown_as_viva_rewrites_it():
    layers = diag.resolve_host_layers(
        process="0.0.0.0:11434", dotenv=None, user=None, machine=None
    )

    assert layers.effective == "127.0.0.1:11434"
    assert any("0.0.0.0" in note and "127.0.0.1" in note for note in layers.notes)


def test_blank_values_count_as_unset():
    layers = diag.resolve_host_layers(process="  ", dotenv="", user=None, machine=None)

    assert layers.source == "default"


# --- candidate_hosts: what to compare against the configured host ---


def test_candidates_start_with_the_configured_host_then_the_three_names():
    urls = diag.candidate_hosts("localhost:11434")

    assert urls == [
        "http://localhost:11434",
        "http://127.0.0.1:11434",
        "http://[::1]:11434",
    ]


def test_candidates_keep_a_distinct_configured_host_first():
    urls = diag.candidate_hosts("http://192.168.1.20:11434")

    assert urls[0] == "http://192.168.1.20:11434"
    assert urls[1:] == [
        "http://localhost:11434",
        "http://127.0.0.1:11434",
        "http://[::1]:11434",
    ]


def test_candidates_follow_the_configured_port():
    assert diag.candidate_hosts("127.0.0.1:9999")[1] == "http://localhost:9999"


# --- classify_failure / summarize_times ---


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TimeoutError("timed out"), "no answer (timed out)"),
        (httpx.ConnectTimeout("timed out"), "no answer (timed out)"),
        (httpx.ReadTimeout("timed out"), "no answer (timed out)"),
        (ConnectionRefusedError("refused"), "refused"),
        (ConnectionError("Failed to connect to Ollama"), "refused or unreachable"),
        (ValueError("x"), "ValueError: x"),
    ],
)
def test_classify_failure(error, expected):
    assert diag.classify_failure(error) == expected


def test_summarize_times_gives_min_median_max():
    assert diag.summarize_times([0.3, 0.1, 0.2]) == "min 0.100s median 0.200s max 0.300s (n=3)"


def test_summarize_times_with_no_successful_calls():
    assert diag.summarize_times([]) == "no successful calls"


# --- connect_probe against a real local socket ---


def test_connect_probe_succeeds_against_a_listening_socket():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        result = diag.connect_probe(socket.AF_INET, ("127.0.0.1", port), timeout=5.0)

    assert result.ok is True
    assert result.error is None
    assert 0.0 <= result.seconds < 5.0


def test_connect_probe_reports_a_closed_port_as_a_failure_not_an_exception():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # The socket is closed now, so nothing listens on `port`.

    result = diag.connect_probe(socket.AF_INET, ("127.0.0.1", port), timeout=5.0)

    assert result.ok is False
    assert result.error is not None


def test_connect_probe_reports_an_unsupported_address_family_as_a_failure(monkeypatch):
    # A machine with IPv6 switched off cannot even create the socket; that is
    # a finding about the machine, not a reason for the diagnosis to crash.
    def no_ipv6(*_args, **_kwargs):
        raise OSError(97, "Address family not supported by protocol")

    monkeypatch.setattr(diag.socket, "socket", no_ipv6)

    result = diag.connect_probe(socket.AF_INET6, ("::1", 11434, 0, 0), timeout=1.0)

    assert result.ok is False
    assert "Address family not supported" in (result.error or "")


# --- scope reading and rendering ---


@pytest.mark.skipif(sys.platform == "win32", reason="registry scopes exist only on Windows")
def test_windows_scopes_read_as_unset_on_other_platforms():
    assert diag.read_windows_env("user") is None
    assert diag.read_windows_env("machine") is None


def test_render_layers_names_the_source_and_every_layer():
    layers = diag.resolve_host_layers(
        process="127.0.0.1:11434", dotenv="localhost:11434", user=None, machine="0.0.0.0"
    )

    text = "\n".join(diag.render_layers(layers))

    assert "process environment" in text
    assert "127.0.0.1:11434" in text
    assert "localhost:11434" in text
    assert "(not set)" in text
    assert "effective" in text.lower()


# --- --hosts option and the IPv6-first penalty hint ---


def test_parse_hosts_option_normalises_each_entry():
    assert diag.parse_hosts_option("127.0.0.1:11434, localhost") == [
        "http://127.0.0.1:11434",
        "http://localhost:11434",
    ]


def test_parse_hosts_option_rejects_an_empty_list():
    with pytest.raises(ValueError):
        diag.parse_hosts_option(" , ")


def _probe(ok: bool, seconds: float, error: str | None = None):
    return diag.ProbeResult(ok=ok, seconds=seconds, error=error)


def test_penalty_hint_when_ipv6_is_tried_first_and_fails_before_ipv4_answers():
    hint = diag.ipv6_first_penalty_hint(
        [("::1", _probe(False, 2.04, "refused")), ("127.0.0.1", _probe(True, 0.01))]
    )

    assert hint is not None
    assert "::1" in hint and "2.0" in hint and "127.0.0.1" in hint


def test_no_penalty_hint_when_ipv6_answers():
    hint = diag.ipv6_first_penalty_hint(
        [("::1", _probe(True, 0.01)), ("127.0.0.1", _probe(True, 0.01))]
    )

    assert hint is None


def test_no_penalty_hint_when_ipv4_is_first():
    assert diag.ipv6_first_penalty_hint([("127.0.0.1", _probe(True, 0.01))]) is None


def test_no_penalty_hint_when_ipv6_fails_but_nothing_answers():
    hint = diag.ipv6_first_penalty_hint(
        [("::1", _probe(False, 2.0, "refused")), ("127.0.0.1", _probe(False, 0.0, "refused"))]
    )

    assert hint is None
