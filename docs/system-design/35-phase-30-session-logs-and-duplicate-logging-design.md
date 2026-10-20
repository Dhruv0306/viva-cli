# System Design Reference -- Part 35: Phase 30 Session Logs and Duplicate Logging

> Part of the full system-design reference. See `README.md` in this folder
> for the complete set of parts. Implementation design for `docs/plan.md`
> Phase 30. Written against `main` at commit `13b3c85` (v0.6.0 released).

Two requests after v0.6.0: make the duplicate-question decisions observable
(declined in Phase 29, now wanted), and name log files by session.

## 35.1 Why the two belong together

Phase 29's design doc (§34.4) recorded that without INFO logs for each
rejected duplicate and each judge verdict, the paraphrase judge's behavior
cannot be seen. Putting those lines on the console would drown the live
question and answer UI, and in Docker the console is the only place the
current loggers write. A log file per session is where detailed lines
belong, and it is also what the requested naming needs.

## 35.2 One log file per session

**Name.** `logs/log_<YYYY_MM_DD>_session_<session id>.log`: the existing
per-day name with the session id added, so a report
(`report-<owner>-<repo>_session_<id>.md`) and the log that explains it can be
matched by id. The request wrote the extension as `.logs`; it is kept as
`.log` (one constant, `LOG_SUFFIX`) because the retention sweep, the
`.gitignore` comment and `scripts/summarize_retrieval_log.py` all expect
`.log`, and a typo in the request is more likely than a deliberate change of
extension. Changing it is one line.

**What goes in it.** Every viva log record emitted while a session is
running, from any logger, at INFO and above: orchestrator, planning,
evaluator, retrieval, `viva.duplicates`, and the HTTP client chatter that
already went to the per-day file. The console is unchanged.

**What the per-day file now holds.** Only records outside any session. A
record inside a session goes to the session's file and not to the day file,
so nothing is written twice and `summarize_retrieval_log.py` cannot count a
retrieval line twice. The day file keeps startup and other non-session
activity. Retention is unchanged: the 3-day sweep matches `log_*.log`, which
covers both kinds.

**How a record finds its session.** The session id lives in a
`contextvars.ContextVar` (`viva.session_logging`).
`Orchestrator.start()` and `resume()` set it for their whole duration; the
Evaluator's worker thread sets it per job, because a new thread does not
inherit the context. `SessionLogRouter`, a logging handler on the root logger
and on the loggers that do not propagate to it, writes each record to the
file of the session in effect and ignores records outside any session. No
log call anywhere had to change.

**Details that matter.**
- The router closes a session's file when `start()`/`resume()` finish, and a
  later record reopens it in append mode, so descriptors do not accumulate
  in a long-running `viva serve` and nothing is truncated.
- A session that runs past midnight keeps one file: the date in the name is
  fixed the first time the session logs.
- A failing log file never raises into the session (`handleError`).
- The session id is sanitized to letters, digits and `._-` before it becomes a
  file name.
- `logging.Handler.release()` is a real method (it releases the handler's
  lock). An early version named the per-session close `release()` and broke
  interpreter shutdown; it is `close_session()`.

**Docker.** `docker-compose.yml` mounts `./logs:/app/logs`, so the files are
readable on the host. `entrypoint.sh` already created and chowned `/app/logs`;
the compose file never mounted it. The CI config check and the smoke test
both pass `./logs` through `check_compose_config.py`.

## 35.3 Duplicate decisions are logged

A new logger, `viva.duplicates`, on the same file-only list as the retrieval
logger, so it reaches the session file and never the console. Lines:

- `Rejected duplicate for session <id> (<reason>): <candidate> | matches:
  <earlier question>`, where the reason is `word overlap`, `embedding
  similarity <x> to <question id>`, or `model judge, similarity <x> to
  <question id>`;
- `Paraphrase judge for session <id>: similarity <x> to <question id> ->
  same fact | different fact | no opinion | candidate: ... | earlier: ...`, for
  every judge call, including the ones that answered "different", which are
  the ones whose absence made the judge unobservable;
- `Asking a duplicate anyway for session <id> (fewer than 3 questions
  asked): ...`, so a rejected line followed by the same question is not a
  contradiction.

To make this possible the three-layer duplicate decision became one method
returning its reason and the matched question
(`Orchestrator._duplicate_reason`), instead of three booleans or'ed together.
`similarity.find_lexical_duplicate()` returns the matched text; the old
`is_lexical_duplicate()` is now a wrapper over it. Questions are cut to 160
characters in a log line.

Behavior of the decision itself is unchanged.

## 35.4 Testing and exit criteria

Tests that fail against the code before them: the router (writes to the right
file, ignores records outside a session, separates two sessions, restores the
context after an error, threads do not inherit it, appends after a release,
one file across midnight, never raises); the CLI wiring (a session record goes
to the session file and not the day file; the duplicates logger is not on the
console); a real `Orchestrator.start()` leaving a session file that contains
the duplicate lines; the Evaluator worker setting its session; every logging
line above; and the compose checker requiring the logs mount. Full suite,
`ruff` and `mypy` clean, also with every timestamp forced equal and
`VIVA_ACCESS_TOKEN` set. No new `Config` field.

## 35.5 What this cannot verify

- **A real Docker run:** that the `./logs` bind mount is writable by the
  container user on the author's machine (Docker Desktop on Windows). The
  config and the entrypoint are checked; a live run is the test.
- **Real threads under `viva serve`:** the context is set per thread in unit
  tests and in a scripted session, not under many concurrent web sessions.
- **The judge itself.** This makes its behavior readable; it does not say
  whether it is good. That needs a run and a reader.

## 35.6 Implementation notes

Full suite 977 passed, 1 skipped in the authoring sandbox, also with every
timestamp forced equal and `VIVA_ACCESS_TOKEN` set; `ruff` and `mypy` clean.
The new tests fail against the code before them (the duplicate-logging tests
and the router tests; the wiring tests fail without the Orchestrator and
Evaluator context).

- **The suite-wide logger reset** (`tests/conftest.py`) now also removes the
  router from the root logger and clears the module global. Without it a CLI
  test would leave a router writing real files into whichever directory the
  next test ran in, the same class of leak Phase 17's fixture exists for.
- **The noisy-logger list is duplicated** in `conftest.py` and `viva/cli.py`
  on purpose (a test pins that they match); `viva.duplicates` was added to
  both.
- **A duplicate can be logged as rejected more than once.** The same
  candidate is regenerated in later rounds, and each time it is rejected the
  line is written; the "asked a duplicate anyway" line says when it is finally
  asked. That is accurate, not a bug.
- **Not done:** the per-day name was not changed beyond adding the session
  file; no Windows or Docker run was possible here.

