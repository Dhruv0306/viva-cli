"""The one place viva builds an `ollama.Client` (Phase 37).

docs/system-design/42-phase-37-ollama-host-diagnosis-design.md §42.10 and
§42.11. Two problems, found when a session failed with nothing but the text
"timed out":

1. One number was used for every kind of wait. A dead address therefore took the
   whole read timeout (60 s for embeddings, 120 s for the LLM) to fail. The
   connect timeout is now separate and short; the read timeouts are unchanged.
2. The `httpx` exception went through untouched. Its text carries no host, no
   model, no operation, and does not say whether the connection or the answer
   timed out, which are different problems. `OllamaCallError` says all of that.

Errors that mean something else (an HTTP error such as "model not found") are
not touched.
"""
from __future__ import annotations

from typing import Any

import httpx
import ollama

# Long enough for a slow network or a name that tries IPv6 first (about two
# seconds on Windows, measured in Phase 37), short enough that an address
# nothing answers on fails in seconds and not after the read timeout.
CONNECT_TIMEOUT_SECONDS = 10.0


class OllamaCallError(RuntimeError):
    """A call to Ollama failed in a way that says nothing useful as raised by
    `httpx`. The original exception is kept as `__cause__`."""


def ollama_timeout(read_seconds: float | None) -> httpx.Timeout | None:
    """`read_seconds` for reading, writing and the connection pool, and the
    shorter of it and `CONNECT_TIMEOUT_SECONDS` for connecting. None keeps
    the old meaning, no timeout at all."""
    if read_seconds is None:
        return None
    return httpx.Timeout(read_seconds, connect=min(read_seconds, CONNECT_TIMEOUT_SECONDS))


_WHAT = {
    "chat": "a chat request",
    "embed": "an embedding request",
    "show": "a model lookup",
}


class OllamaHttp:
    """`ollama.Client` with the timeouts above and explained failures. Exposes
    the three calls viva makes: `chat`, `embed` and `show`."""

    def __init__(self, host: str, read_timeout: float | None) -> None:
        self.host = host
        self.read_timeout = read_timeout
        self._client = ollama.Client(host=host, timeout=ollama_timeout(read_timeout))

    def chat(self, **kwargs: Any) -> Any:
        return self._call("chat", kwargs.get("model"), self._client.chat, (), kwargs)

    def embed(self, **kwargs: Any) -> Any:
        return self._call("embed", kwargs.get("model"), self._client.embed, (), kwargs)

    def show(self, model: str) -> Any:
        return self._call("show", model, self._client.show, (model,), {})

    def _call(
        self,
        operation: str,
        model: Any,
        call: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        what = f"{_WHAT[operation]} with model {model!r}"
        try:
            return call(*args, **kwargs)
        except httpx.ConnectTimeout as exc:
            raise OllamaCallError(
                f"Ollama at {self.host} did not accept a connection within "
                f"{CONNECT_TIMEOUT_SECONDS:g}s ({what}). Check that Ollama is "
                "running and that this is the right host."
            ) from exc
        except httpx.TimeoutException as exc:
            limit = f" within {self.read_timeout:g}s" if self.read_timeout else ""
            raise OllamaCallError(
                f"Ollama at {self.host} accepted the connection but did not "
                f"finish {what}{limit}. It may be busy or still loading a model; "
                "`python scripts/diagnose_ollama_host.py` shows where the time goes."
            ) from exc
        except ConnectionError as exc:
            raise OllamaCallError(
                f"Could not connect to Ollama at {self.host} ({what}): {exc}"
            ) from exc
