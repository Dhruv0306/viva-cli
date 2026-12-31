"""Diagnose why viva cannot reach Ollama, or reaches it slowly.

Phase 37 (docs/system-design/42-phase-37-ollama-host-diagnosis-design.md
§42.5, §42.7). Run it in the same shell and virtual environment you use for
`viva`, from the repository root:

    python scripts/diagnose_ollama_host.py
    python scripts/diagnose_ollama_host.py --timeout 10 --repeat 2
    python scripts/diagnose_ollama_host.py --skip-embed
    python scripts/diagnose_ollama_host.py --llm --hosts 127.0.0.1:11434 \\
        --repeat 1 --timeout 180

The last form imitates a session's first two stages on a host that works: one
LLM call (analysis), then an embedding call (indexing), from a cold start if
the models were stopped first. It shows whether the model loads and the
switch between the two models, not the host, can exceed viva's timeouts.

It changes nothing. It reports, in order:

1. where `OLLAMA_HOST` comes from (process environment, `.env`, the Windows
   user and machine scopes, the default) and which one viva ends up using;
2. proxy settings that could catch some host names and not others;
3. what the host name resolves to, in the order a client would try;
4. how long a plain TCP connect to each address takes (or why it fails);
5. which models Ollama has loaded right now;
6. the same small embedding call, timed through the `ollama` client viva
   uses, against `localhost`, `127.0.0.1` and `[::1]`, rotating the order
   each round so no host is always first; and the loaded models again.

Step 6 sends a real embedding request, which loads the embedding model into
Ollama if it is not loaded. To test a cold start, stop the models first
(`ollama stop <model>`) and run with `--repeat 1`; the first call's time is
then the cold-load time.
"""
from __future__ import annotations

import argparse
import os
import re
import socket
import statistics
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import ollama
from dotenv import dotenv_values

from viva.config import DEFAULT_OLLAMA_HOST as DEFAULT_HOST
from viva.config import _normalize_ollama_host

DEFAULT_PORT = 11434
DEFAULT_EMBEDDING_MODEL = "nomic-embed-text"

_SCHEME = re.compile(r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*)://")


@dataclass(frozen=True)
class HostParts:
    scheme: str
    host: str
    port: int

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host}:{self.port}"


def split_host(value: str) -> HostParts:
    """Read a host string the way the `ollama` client does: no scheme means
    http, no port means 11434 (443 for https), a path is ignored, and an IPv6
    address is written in brackets."""
    value = value.strip()
    if not value:
        raise ValueError("empty host")
    match = _SCHEME.match(value)
    scheme = match.group("scheme") if match else "http"
    rest = value[match.end():] if match else value
    netloc = rest.split("/", 1)[0]
    default_port = 443 if scheme == "https" else DEFAULT_PORT
    if netloc.startswith("["):
        host, _, tail = netloc[1:].partition("]")
        port = int(tail[1:]) if tail.startswith(":") and tail[1:] else default_port
    elif netloc.count(":") == 1:
        host, _, port_text = netloc.partition(":")
        port = int(port_text) if port_text else default_port
    else:
        host, port = netloc, default_port
    return HostParts(scheme=scheme, host=host, port=port)


@dataclass(frozen=True)
class HostLayers:
    process: str | None
    dotenv: str | None
    user: str | None
    machine: str | None
    effective: str
    source: str
    notes: list[str] = field(default_factory=list)


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def resolve_host_layers(
    process: str | None,
    dotenv: str | None,
    user: str | None,
    machine: str | None,
) -> HostLayers:
    """Which value viva uses and why: a real environment variable beats `.env`
    (python-dotenv does not override), `.env` beats the default, and nothing
    else is consulted (config.py)."""
    process, dotenv = _clean(process), _clean(dotenv)
    user, machine = _clean(user), _clean(machine)
    notes: list[str] = []

    if process is not None:
        chosen, source = process, "process environment"
        if dotenv is not None and dotenv != process:
            notes.append(
                f"the .env value {dotenv!r} is ignored: the process "
                "environment variable wins"
            )
    elif dotenv is not None:
        chosen, source = dotenv, ".env"
    else:
        chosen, source = DEFAULT_HOST, "default"

    if process is None:
        for scope, value in (("user", user), ("machine", machine)):
            if value is not None:
                notes.append(
                    f"OLLAMA_HOST is set at the {scope} scope ({value!r}) but "
                    "not in this shell's environment: the shell was opened "
                    "before it was set, or the variable was removed from this "
                    "shell"
                )

    effective = _normalize_ollama_host(chosen)
    if effective != chosen:
        notes.append(
            f"{chosen!r} is a bind-all address; viva rewrites it to "
            f"{effective!r} (Phase 22)"
        )
    return HostLayers(process, dotenv, user, machine, effective, source, notes)


def render_layers(layers: HostLayers) -> list[str]:
    def show(value: str | None) -> str:
        return repr(value) if value is not None else "(not set)"

    lines = [
        "OLLAMA_HOST by layer, highest priority first:",
        f"  process environment : {show(layers.process)}",
        f"  .env file           : {show(layers.dotenv)}",
        f"  Windows user scope  : {show(layers.user)}",
        f"  Windows machine     : {show(layers.machine)}",
        f"  built-in default    : {DEFAULT_HOST!r}",
        f"Effective host for viva: {layers.effective!r} (from {layers.source})",
    ]
    lines += [f"  note: {note}" for note in layers.notes]
    return lines


def read_windows_env(scope: str) -> str | None:
    """OLLAMA_HOST as stored for the Windows user or machine scope. These are
    what `setx` and the Environment Variables dialog write; a shell only sees
    them if it was started after they were set. None on other platforms."""
    if sys.platform != "win32":
        return None
    import winreg

    if scope == "user":
        root, path = winreg.HKEY_CURRENT_USER, "Environment"
    else:
        root = winreg.HKEY_LOCAL_MACHINE
        path = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
    try:
        with winreg.OpenKey(root, path) as key:
            value, _ = winreg.QueryValueEx(key, "OLLAMA_HOST")
    except OSError:
        return None
    return str(value)


def candidate_hosts(configured: str) -> list[str]:
    """The configured host first, then the three names for this machine,
    all on the configured port, without repeats."""
    parts = split_host(configured)
    urls = [parts.url]
    for name in ("localhost", "127.0.0.1", "::1"):
        url = HostParts(parts.scheme, name, parts.port).url
        if url not in urls:
            urls.append(url)
    return urls


def parse_hosts_option(value: str) -> list[str]:
    """`--hosts a,b` as normalised URLs, in the order given."""
    urls = [split_host(item).url for item in value.split(",") if item.strip()]
    if not urls:
        raise ValueError("--hosts needs at least one host")
    return list(dict.fromkeys(urls))


def classify_failure(error: BaseException) -> str:
    # `timed out` and `refused` are different failures with different causes
    # (docs/system-design/42-... §42.1): one means nothing answered, the other
    # means something answered "no".
    if isinstance(error, TimeoutError | httpx.TimeoutException):
        return "no answer (timed out)"
    if isinstance(error, ConnectionRefusedError):
        return "refused"
    if isinstance(error, ConnectionError):
        return "refused or unreachable"
    return f"{type(error).__name__}: {error}"


def summarize_times(values: list[float]) -> str:
    if not values:
        return "no successful calls"
    return (
        f"min {min(values):.3f}s median {statistics.median(values):.3f}s "
        f"max {max(values):.3f}s (n={len(values)})"
    )


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    seconds: float
    error: str | None


def connect_probe(family: int, sockaddr: tuple, timeout: float) -> ProbeResult:
    """One plain TCP connect, timed. Never raises for a network failure."""
    started = time.perf_counter()
    sock: socket.socket | None = None
    try:
        # Created inside the try: a machine with IPv6 switched off cannot
        # create the socket at all, and that is a result, not a crash.
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(sockaddr)
    except OSError as exc:
        return ProbeResult(False, time.perf_counter() - started, classify_failure(exc))
    finally:
        if sock is not None:
            sock.close()
    return ProbeResult(True, time.perf_counter() - started, None)


def ipv6_first_penalty_hint(
    results: list[tuple[str, ProbeResult]],
) -> str | None:
    """`results` is one probe per resolved address, in resolution order. When
    the first is IPv6 and failed, and an IPv4 address then answered, every new
    connection to that name pays the failed attempt's time first. (On Windows
    a refused connection takes about two seconds to be reported.)"""
    if len(results) < 2:
        return None
    first_address, first = results[0]
    if ":" not in first_address or first.ok:
        return None
    for address, probe in results[1:]:
        if probe.ok and ":" not in address:
            return (
                f"hint: this name tries {first_address} first; it failed "
                f"({first.error}) after {first.seconds:.1f}s and only then "
                f"{address} answered, so each new connection to the name "
                f"costs about {first.seconds:.1f}s extra. Using {address} "
                "directly avoids it."
            )
    return None


def _mask_credentials(url: str) -> str:
    return re.sub(r"//[^/@]*@", "//***@", url)


def _family_name(family: int) -> str:
    return {socket.AF_INET6: "IPv6", socket.AF_INET: "IPv4"}.get(family, str(family))


def _models_loaded(url: str) -> str:
    try:
        response = httpx.get(f"{url}/api/ps", timeout=5.0, trust_env=False)
        response.raise_for_status()
        models = response.json().get("models", [])
    except Exception as exc:  # noqa: BLE001 - a probe, report whatever happened
        return f"could not read /api/ps ({classify_failure(exc)})"
    if not models:
        return "none loaded"
    return ", ".join(m.get("name", "?") for m in models)


def _setting(name: str, env_file: Path) -> str | None:
    value = os.environ.get(name)
    if not value and env_file.is_file():
        value = dotenv_values(env_file).get(name)
    return _clean(value)


def _say(text: str = "") -> None:
    print(text, flush=True)


def _section(title: str) -> None:
    _say()
    _say(f"== {title}")


def _report_layers(env_file: Path) -> HostLayers:
    dotenv_value = None
    if env_file.is_file():
        dotenv_value = dotenv_values(env_file).get("OLLAMA_HOST")
    layers = resolve_host_layers(
        process=os.environ.get("OLLAMA_HOST"),
        dotenv=dotenv_value,
        user=read_windows_env("user"),
        machine=read_windows_env("machine"),
    )
    _section("1. Where OLLAMA_HOST comes from")
    _say(f".env file: {env_file.resolve()} ({'found' if env_file.is_file() else 'not found'})")
    for line in render_layers(layers):
        _say(line)
    return layers


def _report_proxies(parts: HostParts) -> None:
    _section("2. Proxy settings")
    proxies = urllib.request.getproxies()
    if not proxies:
        _say("no proxy settings found")
        return
    for scheme, url in sorted(proxies.items()):
        _say(f"  {scheme}: {_mask_credentials(url)}")
    for name in dict.fromkeys((parts.host, "localhost", "127.0.0.1")):
        bypass = urllib.request.proxy_bypass(name)
        _say(f"  bypass for {name}: {'yes' if bypass else 'no'}")


def _report_resolution(parts: HostParts) -> list[tuple[int, tuple]]:
    _section(f"3. What {parts.host!r} resolves to (the order a client tries)")
    try:
        infos = socket.getaddrinfo(parts.host, parts.port, type=socket.SOCK_STREAM)
    except OSError as exc:
        _say(f"  resolution failed: {exc}")
        return []
    addresses: list[tuple[int, tuple]] = []
    for family, _type, _proto, _canon, sockaddr in infos:
        _say(f"  {len(addresses) + 1}. {_family_name(family)} {sockaddr[0]}")
        addresses.append((family, sockaddr))
    return addresses


def _report_connects(
    parts: HostParts, resolved: list[tuple[int, tuple]], timeout: float, repeat: int
) -> None:
    _section("4. Plain TCP connect time per address")
    targets = list(resolved)
    for family, sockaddr in (
        (socket.AF_INET, ("127.0.0.1", parts.port)),
        (socket.AF_INET6, ("::1", parts.port, 0, 0)),
    ):
        if not any(sockaddr[0] == known[1][0] for known in targets):
            targets.append((family, sockaddr))
    for family, sockaddr in targets:
        results = [connect_probe(family, sockaddr, timeout) for _ in range(repeat)]
        good = [r.seconds for r in results if r.ok]
        failures = sorted({r.error for r in results if not r.ok and r.error})
        line = f"  {_family_name(family)} {sockaddr[0]}: {summarize_times(good)}"
        if failures:
            slowest = max(r.seconds for r in results if not r.ok)
            line += f"; failed {len(results) - len(good)}x: {', '.join(failures)} (up to {slowest:.3f}s)"
        _say(line)
    first_probes = []
    for family, sockaddr in resolved:
        first_probes.append((sockaddr[0], connect_probe(family, sockaddr, timeout)))
    hint = ipv6_first_penalty_hint(first_probes)
    if hint:
        _say(f"  {hint}")


def _report_llm(url: str, model: str, timeout: float) -> None:
    _section(f"5b. One LLM call ({model}, timeout {timeout:g}s, {url})")
    client = ollama.Client(host=url, timeout=timeout)
    started = time.perf_counter()
    try:
        client.chat(
            model=model,
            messages=[{"role": "user", "content": "Reply with the single word ok."}],
            options={"num_predict": 8},
        )
    except Exception as exc:  # noqa: BLE001 - classify and keep going
        elapsed = time.perf_counter() - started
        _say(f"  FAILED after {elapsed:.3f}s: {classify_failure(exc)}")
    else:
        _say(f"  ok in {time.perf_counter() - started:.3f}s")
    _say(f"  loaded now: {_models_loaded(url)}")


def _report_embeddings(
    urls: list[str], model: str, timeout: float, repeat: int
) -> None:
    _section(f"6. Timed embedding calls ({model}, timeout {timeout:g}s)")
    times: dict[str, list[float]] = {url: [] for url in urls}
    failures: dict[str, list[str]] = {url: [] for url in urls}
    for round_number in range(repeat):
        shift = round_number % len(urls)
        for url in urls[shift:] + urls[:shift]:
            client = ollama.Client(host=url, timeout=timeout)
            started = time.perf_counter()
            try:
                client.embed(model=model, input=["viva host diagnostic"])
            except Exception as exc:  # noqa: BLE001 - classify and keep going
                elapsed = time.perf_counter() - started
                reason = classify_failure(exc)
                failures[url].append(reason)
                _say(f"  round {round_number + 1} {url}: FAILED after {elapsed:.3f}s: {reason}")
            else:
                elapsed = time.perf_counter() - started
                times[url].append(elapsed)
                _say(f"  round {round_number + 1} {url}: ok in {elapsed:.3f}s")
    _say()
    for url in urls:
        line = f"  {url}: {summarize_times(times[url])}"
        if failures[url]:
            line += f"; failed {len(failures[url])}x ({', '.join(sorted(set(failures[url])))})"
        _say(line)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--env-file", default=".env", type=Path)
    parser.add_argument("--timeout", type=float, default=60.0,
                        help="seconds per network call (viva's embedding client uses 60)")
    parser.add_argument("--repeat", type=int, default=3, help="calls per address or host")
    parser.add_argument("--model", default=None, help="embedding model (default: EMBEDDING_MODEL or nomic-embed-text)")
    parser.add_argument("--skip-embed", action="store_true", help="skip step 6")
    parser.add_argument("--hosts", default=None,
                        help="comma-separated hosts to time in steps 5b and 6 "
                        "instead of the default comparison (e.g. 127.0.0.1:11434)")
    parser.add_argument("--llm", action="store_true",
                        help="also time one small LLM call (step 5b) before the "
                        "embedding calls, to imitate analysis then indexing")
    parser.add_argument("--llm-model", default=None,
                        help="LLM for --llm (default: LLM_MODEL from the environment or .env)")
    args = parser.parse_args(argv)

    layers = _report_layers(args.env_file)
    try:
        parts = split_host(layers.effective)
    except ValueError as exc:
        _say(f"cannot read the effective host: {exc}")
        return 1

    _report_proxies(parts)
    resolved = _report_resolution(parts)
    _report_connects(parts, resolved, min(args.timeout, 10.0), args.repeat)

    try:
        urls = parse_hosts_option(args.hosts) if args.hosts else candidate_hosts(layers.effective)
    except ValueError as exc:
        _say(f"cannot read --hosts: {exc}")
        return 1
    _section("5. Models Ollama has loaded now")
    _say(f"  before: {_models_loaded(urls[0])}")

    if args.llm:
        llm_model = args.llm_model or _setting("LLM_MODEL", args.env_file)
        if llm_model:
            _report_llm(urls[0], llm_model, args.timeout)
        else:
            _say("\n(step 5b skipped: no LLM_MODEL in the environment or .env, pass --llm-model)")

    if args.skip_embed:
        _say("\n(step 6 skipped)")
        return 0

    model = args.model or _setting("EMBEDDING_MODEL", args.env_file) or DEFAULT_EMBEDDING_MODEL
    _report_embeddings(urls, model, args.timeout, args.repeat)
    _say()
    _say(f"  after: {_models_loaded(urls[0])}")
    _say()
    _say("Read the result against the table in docs/system-design/42-phase-37-"
         "ollama-host-diagnosis-design.md §42.5, and paste the whole output.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
