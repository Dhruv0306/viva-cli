# System Design Reference -- Part 42: Phase 37 Diagnose the Ollama Host Failure

> Part of the full system-design reference. See `README.md` in this folder
> for the complete set of parts. Design for `docs/plan.md` Phase 37. Written
> against `main` at v0.8.0. **Status: diagnosis closed (§42.9, §42.10). The
> host's cost is measured; the cause of the original `timed out` is not
> determined, because the failure was never logged. The fix is aimed at both
> (§42.11).**
> Reported 2026-12-30 on Windows with the native CLI.

## 42.1 What happened

The Ollama server was answering on `127.0.0.1:11434`. The `viva start`
runs behaved like this, as reported:

| `OLLAMA_HOST` seen by viva | Result |
|---|---|
| `localhost:11434` in `.env` | analysis failed |
| line commented out in `.env` | analysis passed, then `Session setup failed: timed out` during "Indexing for retrieval..." (twice) |
| `127.0.0.1:11434` in `.env` | every stage worked, and `viva doctor` passed |

Two points about the failure itself, both from the console output:

- The message was `timed out`, not `Failed to connect to Ollama`. The comment
  in `cli.py`'s `doctor` already records the two shapes: a refused connection
  becomes a plain `ConnectionError`, a request that gets no answer raises
  `httpx.ConnectTimeout` or `ReadTimeout`. So the failing request was not
  refused. It got no answer inside its timeout.
- `viva list` shows three sessions from that morning as `FAILED` with the repo
  `(unknown)`, so the setup failures left rows behind (see §42.8).

The question this phase answers, as asked: why did the run fail with
`localhost`, and why did removing the line from `.env` not pick up the
`OLLAMA_HOST` environment variable that was set?

## 42.2 What the code guarantees

Read from the source at this commit, not inferred.

1. **Precedence is process environment, then `.env`, then a hard-coded
   default.** `Config.from_env` calls `load_dotenv(env_file)`, which does not
   override variables that are already set, and then reads
   `os.getenv("OLLAMA_HOST", "http://localhost:11434")` (`config.py`).
2. **Commenting the line out falls back to `localhost`, not to anything the
   Ollama server is configured with.** Nothing in viva reads Ollama's own
   settings, the registry, or the tray application's configuration. If no
   `OLLAMA_HOST` exists in the process environment, the default is the same
   `localhost` that failed in the first row.
3. **A bind-all value is rewritten, nothing else is.** `0.0.0.0`, `[::]` and
   `::` become `localhost` (Phase 22, §27.12). `127.0.0.1`, `localhost` and LAN
   names are passed through exactly as given.
4. **Every stage receives the same host string.** `OllamaClient` (analysis,
   question generation, grading) and `OllamaEmbeddingClient` (indexing,
   retrieval) are both built as `ollama.Client(host=config.ollama_host,
   timeout=...)` (`llm_client.py`, `embedding_client.py`), and `viva doctor`
   uses the same host with a 5 second timeout. The stages cannot differ by the
   host they use. They differ by timeout (120 s for the LLM client, 60 s for
   the embedding client, 5 s for `doctor`) and by what each one asks Ollama to
   do.

Consequence of 4: "analysis passed but indexing failed" with one fixed host
string is not explained by the host string alone. Something that differs per
stage has to be part of the answer.

## 42.3 Why an environment variable may not have been used

Prior art: Phase 22 (§27.12) already found that `OLLAMA_HOST` is overloaded.
For the server it is a bind address; viva reads the same name as a client URL,
and a real environment variable beats `.env`.

For a variable to reach viva, it must exist in the environment of the process
that runs `viva`. These are the ways it would not, and none can be ruled in or
out from the code:

- The shell was opened before the variable was set (`setx` and the Windows
  environment dialog only affect processes started afterwards).
- It was set in a different scope than the one the shell reads (user, machine,
  or only the current shell).
- The server's own setting lives in the Ollama application and is not an
  operating system variable at all.
- It was set to a value that fails the same way, such as a bind-all address,
  which §27.12 covers.

What can be said from the code: if the variable existed in that shell, viva
would have used it, and `viva doctor` would have printed it. `doctor` shows the
resulting host but not which layer supplied it, which is part of why this took
a manual experiment to find.

## 42.4 Hypotheses

| | Hypothesis | What it predicts |
|---|---|---|
| H1 | `localhost` resolves to `::1` first, Ollama listens on IPv4 only, and the IPv6 attempt stalls instead of being refused. | Connecting to `::1:11434` hangs or is slow; `127.0.0.1` is instant. |
| H2 | A proxy variable (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`) applies to `localhost` but not `127.0.0.1`, because `NO_PROXY` lists one name and not the other. | A proxy variable exists; the request to `localhost` goes through it. |
| H3 | The variable was not in the process environment (§42.3), so the default `localhost` applied and the first two rows tested the same host. | `$env:OLLAMA_HOST` is empty in the shell that ran `viva`. |
| H4 | **A cold model load, not the host.** The first call to each model must load it. A large LLM can take longer than its 120 s timeout to load; the embedding model can then be slow to load beside it and exceed 60 s. The third row worked because both models were already loaded by the earlier attempts. | `ollama ps` shows the models loaded after the failures; a first embedding call after `ollama stop` takes close to or over 60 s on any host string. |
| H5 | Something else on the machine (VPN, firewall, hosts file). | None of the above explains it. |

H4 matters most for how the report is read. The three runs changed the host
**and** the warm state of Ollama at the same time, and warm state alone fits
the whole table: attempt 1 pays the LLM load, attempt 2 pays the embedding
load, attempt 3 pays neither. That does not make the host innocent. It means
the runs cannot separate the two, so the experiment in §42.5 holds one fixed
while varying the other.

## 42.5 Experiment

**Easiest route:** `scripts/diagnose_ollama_host.py` does steps 1, 2 and 4
below and the model residency part of step 3 in one run, read-only, and prints
a report to paste into §42.9:

```powershell
python scripts/diagnose_ollama_host.py                  # warm models, host comparison
ollama stop <LLM_MODEL>; ollama stop nomic-embed-text   # then, for the cold start:
python scripts/diagnose_ollama_host.py --repeat 1
```

For a failing `localhost` the script waits the full `--timeout` per attempt
(60 s by default, viva's embedding timeout), so three rounds against a stalled
address take minutes; `--timeout 10 --repeat 2` is quicker. Remove any
`OLLAMA_HOST` from the shell first (`Remove-Item Env:OLLAMA_HOST`), or the
process variable hides the `.env` value being tested.

The manual commands below do the same thing and are the reference for what the
script measures. Run in PowerShell, in the same shell and `.venv` used for
`viva`. Everything is read-only except stopping loaded models in step 3.
Record the output in §42.9.

1. **Which layer supplied the host.**
   ```powershell
   $env:OLLAMA_HOST
   [Environment]::GetEnvironmentVariable("OLLAMA_HOST", "User")
   [Environment]::GetEnvironmentVariable("OLLAMA_HOST", "Machine")
   Select-String -Path .env -Pattern "OLLAMA_HOST"
   $env:HTTP_PROXY; $env:HTTPS_PROXY; $env:ALL_PROXY; $env:NO_PROXY
   ```
   Settles H3 and H2.
2. **What `localhost` means here and who is listening.**
   ```powershell
   [System.Net.Dns]::GetHostAddresses("localhost") | ForEach-Object { $_.IPAddressToString }
   Get-NetTCPConnection -LocalPort 11434 -State Listen | Select-Object LocalAddress, OwningProcess
   Test-NetConnection -ComputerName 127.0.0.1 -Port 11434
   Test-NetConnection -ComputerName ::1 -Port 11434
   ```
   Settles H1: is `::1` listed first, and does it answer.
3. **Cold start with the host held fixed.** Use `127.0.0.1`, the host that
   worked.
   ```powershell
   ollama stop <LLM_MODEL>; ollama stop nomic-embed-text   # or restart Ollama
   Measure-Command { python -c "import ollama; ollama.Client(host='http://127.0.0.1:11434', timeout=300).embed(model='nomic-embed-text', input=['x'])" }
   ollama ps
   ```
   If the first embedding call is near or above 60 seconds on the good host,
   H4 is the cause of the indexing failure.
4. **Warm host comparison.** With both models loaded, time the same call
   against each name, five times each, alternating:
   ```powershell
   foreach ($h in "localhost","127.0.0.1","[::1]") {
     1..5 | ForEach-Object {
       (Measure-Command { python -c "import ollama; ollama.Client(host='http://${h}:11434', timeout=60).embed(model='nomic-embed-text', input=['x'])" }).TotalSeconds
     }
   }
   ```
   Using the `ollama` client, not `curl.exe`, keeps viva's own code path
   (`httpx`) in the measurement.

| Outcome | Conclusion |
|---|---|
| Step 3 slow on the good host | H4: the failures were cold starts. The host was incidental. |
| Step 4: `localhost` and `[::1]` slow or failing, `127.0.0.1` fast | H1 confirmed. |
| Step 1 shows a proxy that skips only one name | H2 confirmed. |
| Step 1 shows no variable in the shell | H3 confirmed for that run. |
| Several hold | Report each; they are not exclusive. |

## 42.6 Candidate fixes

Chosen only after §42.9 is filled in. Listed so the experiment can be judged
against what it would change.

- **F1. Default to `http://127.0.0.1:11434`** in `config.py` and
  `.env.example`, if H1 is confirmed. One line each; `localhost` stays valid.
- **F2. Make `viva doctor` show the source of the host** (process environment,
  `.env`, or default), warn when a process variable overrides `.env`, and time
  one real embedding call so a cold start shows up there and not mid-session.
- **F3. Separate connect and read timeouts.** Pass an `httpx.Timeout` with a
  short connect timeout (a few seconds) and the current read timeout, so a dead
  address fails in seconds instead of after 60 or 120. This is standard
  practice and worthwhile whatever the cause.
- **F4. Name the host and stage in the failure message.** `Session setup
  failed: timed out` says neither. It should say which stage, which host and
  that the request got no answer.
- **F5. Warm the models** before the first real call, with a generous timeout,
  if H4 is confirmed.

F2 to F4 are likely to be built regardless of the outcome. F1 and F5 depend on
the result.

## 42.7 Deliverables and exit criteria

1. `scripts/diagnose_ollama_host.py` (patch 0095): read-only. Prints the
   layers from step 1 (process environment, `.env`, the Windows user and
   machine scopes, the default, and which one wins), proxy settings, the
   resolved addresses and their order, per-address connect times, `/api/ps`
   residency before and after, and timed embedding calls against `localhost`,
   `127.0.0.1` and `[::1]` through the `ollama` client, rotating the order each
   round. The pure parts and the local-socket probe are unit tested.
2. §42.9 filled in with real output from the machine that failed.
3. A fix design (next part) that picks from §42.6 using §42.9, then the usual
   patches with failing-first tests.

Exit: the cause (or causes) named with evidence from §42.9, and a decision on
F1 to F5.

## 42.8 Noticed, not part of this phase

- Failed setup sessions appear in `viva list` with repo `(unknown)` and no
  commit even when ingest completed. The repo metadata appears to be written
  late; to be checked in `orchestrator.py` before deciding whether it is a bug.

## 42.9 Findings, round 1 (2026-12-30)

Collected with `scripts/diagnose_ollama_host.py` on the machine that failed:
Ollama on `127.0.0.1:11434`, `.env` holding `OLLAMA_HOST=http://localhost:11434`,
and the process variable removed from the shell first.

| Step | Result |
|---|---|
| Layers | process environment: not set. `.env`: `http://localhost:11434`. Windows user scope: `127.0.0.1:11434`. Windows machine scope: `127.0.0.1:11434`. Effective for viva: `http://localhost:11434`, from `.env`. |
| Proxies | none found |
| `localhost` resolves to | `::1` first, then `127.0.0.1` |
| TCP connect | `::1`: refused after about 2.03 s every time (three samples; the script reports the slowest per run, 2.036 s and 2.029 s). `127.0.0.1`: 0.000 to 0.011 s. |
| Embedding call, models already loaded | `localhost`: 2.057 s. `127.0.0.1`: 0.026 to 0.027 s. `[::1]`: failed after 2.02 to 2.04 s (three samples). |
| Embedding call, models stopped first | first call to `localhost`: 6.402 s, and 8.701 s in the earlier run. The following call to `127.0.0.1`: 0.056 s. |

### How each hypothesis stands

- **H1, partly.** The IPv6 attempt does not stall: it is refused, because
  nothing listens on `::1`. The weaker form holds and is measured: `localhost`
  is tried as `::1` first, which Windows reports as refused after about 2.03 s,
  so every new connection to that name pays about 2 s before IPv4 answers. The
  two warm calls differ by 2.03 s, which is the refused-connection time.
- **H2, refuted.** No proxy is configured.
- **H3, a mechanism is confirmed, the timing is not.** An operating-system
  variable exists at both the user and machine scope with the value
  `127.0.0.1:11434`. viva reads only the process environment (§42.2), and a
  process sees a Windows-scope variable only if it started after the variable
  was set. For an editor, usually the whole application has to be restarted, not
  just a new terminal tab. If the shell that ran the failing sessions was
  started earlier, the line commented out in `.env` meant the default
  `http://localhost:11434`, the same host string as the first row. Then the
  first two rows tested the same host, and the host cannot be why they differed.
  What the data cannot say is when the Windows-scope variable was created, so
  whether that shell lacked it is an inference, not an observation.
- **H4, refuted for the embedding model alone.** Loading `nomic-embed-text`
  cold took about 4.4 to 6.7 s once the 2.03 s of host delay is subtracted, a
  tenth of the 60 s limit. Not tested: the LLM's cold load, and the switch
  between the LLM and the embedding model when both compete for memory.
- **H5, nothing points to it.**

### What this explains and what it does not

Explained: a fixed cost of about 2.03 s on each new connection to `localhost`
on this machine, and why `.env` having no `OLLAMA_HOST` did not use the Windows
variable (viva has no way to see it).

Not explained: the `timed out` itself. No measurement here timed out. A 2 s
host delay cannot by itself exhaust a 60 s embedding timeout or a 120 s LLM
timeout, so the original failures need another cause, and the cold LLM load or
the model switch is the one candidate still open.

## 42.10 Findings, round 2 (2026-12-30)

**The model-switch run**, from a cold start with the host held on `127.0.0.1`.
A fresh shell had the process variable `127.0.0.1:11434`, so `.env` was ignored
as designed.

| Call | Time | viva's limit |
|---|---|---|
| One LLM call (`gemma4:e4b`), nothing loaded | 9.977 s | 120 s |
| Embedding call (`nomic-embed-text`) with the LLM already loaded | 1.612 s | 60 s |

Afterwards Ollama listed both models as loaded. So H4 is refuted for the LLM
and for the switch between the two models, as it already was for the embedding
model alone: loading costs a tenth or less of the limits.

**The log of a failed session** could not be searched, and the reason is in the
code, not on the machine. The setup failure handler in `Orchestrator.start`
does three things: stores `str(exc)` in the session row, prints
`Session setup failed: <message>`, and re-raises. It does not log. The only
thing recorded anywhere was the text `timed out`: no exception type, no stage
(the row's status is overwritten with `FAILED`), no elapsed time, no host and no
traceback. The `ollama` client does not add any of that either, because both
Ollama clients call it directly and let the `httpx` exception through.

One more piece of evidence from `viva list` timestamps: the failed session
`840704c61e8e` was created at 09:21:30 UTC and the next run began at 09:23:27,
117 seconds later, including the time spent editing `.env`. Cloning, analysis
(which finished) and the failure all fit inside that, which is compatible with
one 60 s embedding timeout firing and not with a 120 s one.

### Conclusion

- **Measured, and fixable:** `localhost` costs about 2.03 s per new connection
  on this machine because `::1` is tried first.
- **Confirmed mechanism:** a Windows-scope `OLLAMA_HOST` is invisible to a
  process started before it was set, so a missing `.env` line fell back to the
  default `localhost`, and the first two runs most likely tested the same host.
- **Not determined:** why a single call exceeded its timeout that morning. No
  timeout reproduced, and every load and host cost measured is far smaller than
  the limits. Plausible, unconfirmed: Ollama busy with work left over from the
  abandoned earlier requests, or memory pressure from another program. The
  evidence to settle it was never recorded.

The second point is the real defect: a failed setup left nothing to diagnose
from. The fix therefore improves what is recorded as much as what is configured.

## 42.11 Decisions

| Fix | Decision | What it is |
|---|---|---|
| F1 default to `127.0.0.1` | build | The default host and the bind-all rewrite (`0.0.0.0`, `[::]`) become `127.0.0.1` instead of `localhost`; `.env.example` and the README say so. `localhost` stays valid when written explicitly. |
| F2 `doctor` shows the host's source | build | Print the host viva uses and where it came from, and warn when a process variable overrides a different `.env` value. No extra embedding call: `doctor` stays quick, and the script covers deep checks. |
| F3 separate connect and read timeouts | build | Connect timeout 10 s (a constant, not a setting); read timeouts unchanged (120 s LLM, 60 s embeddings). A dead address now fails in seconds. |
| F4 record and explain failures | build | (a) A setup failure is logged with its traceback, the stage it happened in and the elapsed time, to the session log, and the stage goes into the message shown and stored. (b) Both Ollama clients raise `OllamaCallError` naming the host, the model, the operation, whether the connection or the answer timed out, and the limit. |
| F5 warm the models first | no | Measured loads (10 s and 1.6 s) are far below the limits. |

Not changed: the read timeout values, retries, and anything in the session
loop. The release is a patch release, v0.8.1: a bug fix and better diagnostics,
no new behavior in planning or evaluation.

Patches, each with a test that fails first: F4a (log the failure), F3 with F4b
(timeouts and explained errors), F1 (default host), F2 (`doctor`).

## 42.12 Implementation notes

What was built, so the document matches the code.

- **F4a, logging the failure** (`orchestrator.py`). The handler in `start()` now
  reads the stage from the session status, which the pipeline sets on entering
  each stage and which `set_failed` is about to overwrite, then calls
  `logger.exception("Session %s setup failed during %s after %.1fs", ...)`. The
  console and web message is `Session setup failed during <stage>: <message>`.
  The stored `error_message` is `<message> (during <stage>)`, without the
  prefix, because resuming a failed session already wraps it as "failed before
  completing setup: <stored text>". Stage words: cloning and sampling, analysis,
  indexing, planning.
- **F3 and F4b, the clients** (`ollama_http.py`). `OllamaHttp` builds the one
  `ollama.Client` and is what `OllamaClient` and `OllamaEmbeddingClient` hold as
  `_client`. Connect timeout `min(read timeout, 10 s)`; `None` still means no
  timeout. It raises `OllamaCallError` (a `RuntimeError`, original exception as
  `__cause__`) for a connect timeout, a read timeout and a refused connection;
  other errors, such as an HTTP "model not found", pass through unchanged. The
  read-timeout message points to `scripts/diagnose_ollama_host.py`.
- **F1, the default** (`config.py`). `DEFAULT_OLLAMA_HOST =
  "http://127.0.0.1:11434"`. A bind-all value is rewritten to `127.0.0.1`, which
  supersedes the rewrite to `localhost` described in §27.12. An explicit
  `localhost` passes through. The diagnostic script reads the same constant.
- **F2, `doctor`** (`cli.py`, `config.ollama_host_source`). A pure function over
  an environment mapping and the `.env` file; equal values count as `.env`
  because python-dotenv has already copied the `.env` value into the environment
  by then. The override warning is not a failure.

### Still true after this phase

The original `timed out` is not explained and cannot be. What changed is that the
next one will name its stage, host, call and which timeout fired, in the session
log as well as on the console.

### Check on a real run

1. `viva doctor` with the variable set in the shell and a different `.env` value
   shows the warning; with neither shows `(built-in default)`.
2. A refused host: `$env:OLLAMA_HOST = "http://127.0.0.1:9"` then `viva start`
   on a small repo. Expect `Session setup failed during analysis: Could not
   connect to Ollama at http://127.0.0.1:9 (a chat request with model ...)`.
3. A host that never answers: `$env:OLLAMA_HOST = "http://10.255.255.1:11434"`.
   Expect failure after about 10 s with "did not accept a connection within 10s".
4. In both failures, `Select-String -Path logs\*<id>*.log -Pattern "setup failed
   during"` finds the logged line with a traceback.
5. A normal session on `viva-cli-test-c` still completes, and `viva doctor`
   passes.

## 42.13 Found in the first real run of the fixes (2026-12-31)

Run on the machine that failed, from the pushed branch, with the checks listed
in §42.12.

| Check | Result |
|---|---|
| `viva doctor`, `.env` copied from `.env.example`, Windows variable present | printed the host and its source, **and a false warning** (below) |
| Refused host `http://127.0.0.1:9` | failed in 4.4 s: `Session setup failed during analysis: Could not connect to Ollama at http://127.0.0.1:9 (a chat request with model 'gemma4:e4b')`. **The traceback printed on the console**, twice (below). |
| Host that never answers `http://10.255.255.1:11434` | failed in 13.3 s of which 10 s was the connect timeout: `Ollama at ... did not accept a connection within 10s (a chat request ...)`; same traceback noise |
| Normal session on `viva-cli-test-c` | completed; 4 questions asked; plan line `source_files=1 ... items=2`, then 5 after replenishment |

Two defects in the fixes themselves, both repaired in follow-up patches:

- **A false override warning.** `.env` held `http://127.0.0.1:11434` and the
  Windows variable held `127.0.0.1:11434`, and `doctor` said the `.env` value was
  ignored. `ollama_host_source` compared strings. It now compares scheme, host
  and port after parsing (`parse_ollama_host`, now the one reader of host strings,
  also used by the diagnostic script), so a missing scheme or port, case and a
  trailing slash are not differences. `localhost` against `127.0.0.1` still is,
  because the name is what cost two seconds.
- **Tracebacks on the console.** The failure was logged with `logger.exception`
  and the console handler printed the whole traceback, with its chained cause,
  above the one-line message. A record carrying `TRACEBACK_FILE_ONLY` now keeps
  its traceback in the log files only, through a console formatter that formats a
  copy of the record; only the setup failure sets it, so no other traceback
  changes.

Both were missed by the unit tests because the tests asserted what the code
logged and compared, not what a terminal showed for realistic inputs. The real
run is what found them.
