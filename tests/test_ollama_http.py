"""Tests for viva/ollama_http.py (Phase 37, docs/system-design/42-phase-37-
ollama-host-diagnosis-design.md §42.11, F3 and F4b)."""
from __future__ import annotations

import socket
import time

import httpx
import ollama
import pytest

import viva.ollama_http as ollama_http
from viva.embedding_client import OllamaEmbeddingClient
from viva.llm_client import OllamaClient
from viva.ollama_http import (
    CONNECT_TIMEOUT_SECONDS,
    OllamaCallError,
    OllamaHttp,
    ollama_timeout,
)


# --- F3: a separate, short connect timeout ---


def test_connect_timeout_is_short_and_the_rest_follow_the_read_timeout():
    timeout = ollama_timeout(60.0)

    assert isinstance(timeout, httpx.Timeout)
    assert timeout.connect == CONNECT_TIMEOUT_SECONDS == 10.0
    assert timeout.read == timeout.write == timeout.pool == 60.0


def test_a_read_timeout_shorter_than_the_connect_timeout_wins():
    assert ollama_timeout(3.0).connect == 3.0


def test_no_read_timeout_means_no_timeout_at_all():
    # OllamaClient accepts timeout=None, meaning "never time out".
    assert ollama_timeout(None) is None


def test_the_ollama_client_is_built_with_that_timeout(monkeypatch):
    seen = {}

    def recorder(**kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(ollama_http.ollama, "Client", recorder)

    OllamaHttp("http://127.0.0.1:11434", 120.0)

    assert seen["host"] == "http://127.0.0.1:11434"
    assert seen["timeout"].connect == 10.0 and seen["timeout"].read == 120.0


def test_both_viva_clients_use_the_wrapper():
    assert isinstance(OllamaClient("m", 0.3, "http://127.0.0.1:11434")._client, OllamaHttp)
    assert isinstance(
        OllamaEmbeddingClient("nomic-embed-text", "http://127.0.0.1:11434")._client, OllamaHttp
    )


# --- F4b: failures that name the host, the call and which timeout fired ---


class _Raises:
    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.calls: list[tuple] = []

    def _fail(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise self.error

    chat = embed = show = _fail


def _http_with(error: BaseException) -> tuple[OllamaHttp, _Raises]:
    http = OllamaHttp("127.0.0.1:11434", 60.0)
    stub = _Raises(error)
    http._client = stub
    return http, stub


def test_a_connect_timeout_says_nothing_accepted_the_connection():
    http, _ = _http_with(httpx.ConnectTimeout("timed out"))

    with pytest.raises(OllamaCallError) as caught:
        http.embed(model="nomic-embed-text", input=["x"])

    message = str(caught.value)
    assert "127.0.0.1:11434" in message
    assert "did not accept a connection within 10s" in message
    assert "embedding request" in message and "nomic-embed-text" in message
    assert isinstance(caught.value.__cause__, httpx.ConnectTimeout)


def test_a_read_timeout_says_the_connection_worked_but_no_answer_came():
    http, _ = _http_with(httpx.ReadTimeout("timed out"))

    with pytest.raises(OllamaCallError) as caught:
        http.chat(model="gemma4:e4b", messages=[])

    message = str(caught.value)
    assert "accepted the connection but did not finish" in message
    assert "chat request" in message and "gemma4:e4b" in message
    assert "within 60s" in message
    assert "diagnose_ollama_host.py" in message


def test_a_refused_connection_names_the_host():
    http, _ = _http_with(ConnectionError("Failed to connect to Ollama. Please check ..."))

    with pytest.raises(OllamaCallError) as caught:
        http.show("gemma4:e4b")

    message = str(caught.value)
    assert "Could not connect to Ollama at 127.0.0.1:11434" in message
    assert "model lookup" in message and "gemma4:e4b" in message
    assert "Failed to connect to Ollama" in message


def test_other_errors_pass_through_unchanged():
    error = ollama.ResponseError("model 'x' not found", 404)
    http, _ = _http_with(error)

    with pytest.raises(ollama.ResponseError) as caught:
        http.chat(model="x", messages=[])

    assert caught.value is error


def test_arguments_are_forwarded_and_the_result_returned(monkeypatch):
    http = OllamaHttp("127.0.0.1:11434", 60.0)

    class _Ok:
        def embed(self, **kwargs):
            return {"embeddings": [[1.0]], "seen": kwargs}

    http._client = _Ok()

    result = http.embed(model="m", input=["a"])

    assert result == {"embeddings": [[1.0]], "seen": {"model": "m", "input": ["a"]}}


# --- against real sockets, no Ollama needed ---


def test_a_closed_port_is_reported_as_a_connection_failure():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    http = OllamaHttp(f"http://127.0.0.1:{port}", 5.0)

    with pytest.raises(OllamaCallError, match="Could not connect to Ollama at"):
        http.embed(model="m", input=["x"])


def test_a_server_that_never_answers_fails_at_the_read_timeout():
    # Listening but never accepting: the kernel completes the TCP handshake,
    # the request is sent, and nothing ever comes back.
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        http = OllamaHttp(f"http://127.0.0.1:{port}", 0.5)

        started = time.monotonic()
        with pytest.raises(OllamaCallError, match="accepted the connection but did not finish"):
            http.embed(model="m", input=["x"])
        elapsed = time.monotonic() - started

    assert elapsed < 5.0
