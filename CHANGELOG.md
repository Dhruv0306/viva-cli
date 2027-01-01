# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Version numbers mark meaningful milestones rather than a stability
promise -- this project is pre-1.0 and, per the README, "not yet ready
for general use."

## [Unreleased]

### Added

- `scripts/check_docs.py`: reports relative Markdown links and backticked
  `src/`, `tests/`, `scripts/` and `docs/` paths (and `path::Symbol` names) that
  do not exist, with a reasoned allowlist in `docs/check_docs_allowlist.txt`.
  Runs in the lint job and in the ordinary test suite. Phase 36.

### Fixed

- `docs/design.md` pointed at a file called `system-design-full.md`, which no
  longer exists; it now points at `docs/system-design/README.md`.

## [0.8.1] - 2027-01-01

Phase 37: a failed session now leaves evidence, Ollama failures say what failed, and the default host no longer costs two seconds per connection on Windows. See
[`docs/system-design/42-phase-37-ollama-host-diagnosis-design.md`](docs/system-design/42-phase-37-ollama-host-diagnosis-design.md).

### Fixed

- A failed `viva start` stored and printed `str(exc)` and never logged it, so a
  failed session left only the text "timed out". The failure is now logged with
  its traceback, the stage it happened in (cloning and sampling, analysis,
  indexing or planning) and the seconds since the session was created, and the
  message reads `Session setup failed during <stage>: <message>`.
- Both Ollama clients used one number for every wait, so an address nothing
  answered on took the full read timeout (60 s embeddings, 120 s LLM) to fail,
  and the error was the bare `httpx` text. There is now a separate 10 s connect
  timeout, and a failure raises `OllamaCallError` naming the host, the call and
  the model and saying whether the connection or the answer timed out.
  Read timeouts are unchanged.
- `viva doctor` no longer reports `.env` as ignored when the environment names
  the same host in another spelling (`http://127.0.0.1:11434` against
  `127.0.0.1:11434`); hosts are compared by scheme, host and port.
- A setup failure's traceback goes to the session log file only; the console
  shows one line, not a hundred.

### Changed

- The default `OLLAMA_HOST`, and the target of a bind-all value (`0.0.0.0`,
  `[::]`), is `http://127.0.0.1:11434` instead of `localhost`. On Windows
  `localhost` is tried as `::1` first, which was measured at about 2.03 s per
  new connection before IPv4 answered. An explicit `localhost` still works.
  `.env.example` and the README follow.
- `viva doctor` prints where `OLLAMA_HOST` came from (built-in default, process
  environment or `.env`), and warns, without failing, when the environment
  overrides a different `.env` value. A Windows user or machine variable only
  reaches a terminal opened after it was set, which made a `.env` line look
  ignored.

### Added

- `scripts/diagnose_ollama_host.py`: a read-only report for "viva cannot reach
  Ollama, or reaches it slowly". It shows where `OLLAMA_HOST` comes from
  (process environment, `.env`, the Windows user and machine scopes, the
  default), proxy settings, what the host name resolves to, TCP connect times
  per address, the models Ollama has loaded, and timed embedding calls against
  `localhost`, `127.0.0.1` and `[::1]`. It warns when a name tries IPv6 first
  and pays for a failed attempt before IPv4 answers, accepts `--hosts` to time
  specific hosts, and `--llm` to time one LLM call before the embedding calls
  (imitating analysis then indexing). Phase 37, see
  [`docs/system-design/42-phase-37-ollama-host-diagnosis-design.md`](docs/system-design/42-phase-37-ollama-host-diagnosis-design.md).

## [0.8.0] - 2026-12-30

Phase 35: the question plan is bounded by distinct content, so a tiny repo is no longer planned for questions its code cannot support. See
[`docs/system-design/40-phase-35-bounded-question-plan-design.md`](docs/system-design/40-phase-35-bounded-question-plan-design.md).

### Fixed

- A repo with one source file planned the same question twice: with a large
  budget the plan held three file-level items that targeted exactly the code
  of their module-level twins. The planner now uses the same "same question"
  rule that replenishment has used since Phase 26.
- `testing_strategy` was planned for a repo with no test files, falling back
  to the largest source module. It is now planned only when the Analyzer saw
  at least one test file (co-located tests such as Go's `*_test.go` still count).

### Changed

- The architecture quota scales with the number of non-test source files in
  the profile: one file plans only the `overview` and `pipeline` topics, the
  extra round per topic needs four or more files, and a profile with no
  sampled files keeps the full quota. A one-file repo with no tests now plans
  5 questions instead of 10 (17 at a budget of 20).
- Each plan logs one INFO line with the source file count, whether tests
  exist, the number of architecture topics, the extra-round decision and the
  item count.

## [0.7.0] - 2026-12-18

Phases 30 to 34: per-session log files and duplicate logging, a resume line and early skipping of duplicate questions, grammar download failures handled once per run and shown in the console and the report, support for both the 1.x and 2.x API of `tree-sitter-language-pack`, and the grammar cache volume removed. See
[`docs/system-design/35-phase-30-session-logs-and-duplicate-logging-design.md`](docs/system-design/35-phase-30-session-logs-and-duplicate-logging-design.md),
[`docs/system-design/36-phase-31-resume-log-and-early-skip-design.md`](docs/system-design/36-phase-31-resume-log-and-early-skip-design.md),
[`docs/system-design/37-phase-32-grammar-download-failure-design.md`](docs/system-design/37-phase-32-grammar-download-failure-design.md),
[`docs/system-design/38-phase-33-grammar-pack-2x-compatibility-design.md`](docs/system-design/38-phase-33-grammar-pack-2x-compatibility-design.md)
and
[`docs/system-design/39-phase-34-drop-grammar-cache-volume-design.md`](docs/system-design/39-phase-34-drop-grammar-cache-volume-design.md).

### Fixed

- Python docstrings were no longer extracted with `tree-sitter-language-pack`
  1.29.0, which names the node `docstring` instead of `string`; the extractor
  now accepts both (and the older wrapped shape). A fresh install or Docker
  build resolves the newest pack, so CI and the image had picked this up.
- A tree-sitter grammar that could not be downloaded was retried for every
  file in that language (a real Docker run lost about 6 minutes to 14 failed
  downloads of the Java grammar, with a traceback each). Grammars are now
  fetched once per analysis run; languages that could not be obtained fall back
  to line-window extraction at once, with one warning and no traceback. The
  failure is remembered for that run only.
- A grammar download failure is no longer counted as a parse failure of that
  language's source in the analysis stats.

### Added

- viva now runs on both the 1.x and the 2.x API of `tree-sitter-language-pack`
  (2.x removed `get_parser`, `download`, `downloaded_languages` and
  `cache_dir`). One module, `viva.analyzer.pack`, is the only place that knows
  the difference; it lets the widened version bound proposed by Dependabot
  pass CI unchanged. See
  [`docs/system-design/38-phase-33-grammar-pack-2x-compatibility-design.md`](docs/system-design/38-phase-33-grammar-pack-2x-compatibility-design.md).
- The report, `viva analyze` and the Analysis stage line now say when files
  were read as plain text because a grammar could not be downloaded. The report
  has a new `analysis_notes` field (an `Analysis:` line in Markdown, a row in
  HTML, a new key in JSON; nothing is removed). A profile that is missing or
  older than the field gives no note and never an error.
- The Docker image ships every tree-sitter grammar viva uses, in the `viva`
  user's cache, and CI checks that they load with the network off.
- One log file per session: `logs/log_<YYYY_MM_DD>_session_<id>.log`, holding
  every log record emitted while that session ran, from any logger. The
  per-day `log_<date>.log` now holds only records outside a session, so
  nothing is written twice. `./logs` is mounted in `docker-compose.yml`, so
  the files are readable on the host.
- A file-only `viva.duplicates` logger: each rejected duplicate question with
  its reason (word overlap, embedding similarity, or the model judge) and the
  question it matched, every paraphrase-judge call and verdict (including
  "different fact" and "no opinion"), and each duplicate asked anyway.

### Changed

- `docker-compose.yml` no longer mounts the `tree_sitter_cache` volume. The
  image bakes the grammars in, and a non-empty volume at that path hides them
  (an existing volume, or any pack upgrade, since the cache path contains the
  pack version). `entrypoint.sh` no longer touches the cache path and
  `scripts/check_compose_config.py` fails if a volume is mounted there. If you
  ran an earlier version, remove the unused volume once with
  `docker volume rm viva-cli_tree_sitter_cache`; leaving it does no harm.
- Once 3 questions have been asked, a duplicate question is skipped in the
  round it is rejected instead of staying pending and being regenerated every
  round (a real session rejected 39 candidates for 20 questions asked, 13
  identical to one already asked). Below 3 asked, nothing changes. What counts
  as a duplicate is unchanged.
- A resumed session logs one line, `Resuming session <id> from status ...: N
  question(s) answered, M pending, S of D answer-seconds used`, so the session's
  log shows where the two runs join.
- `scripts/summarize_retrieval_log.py` is now pointed at the per-session
  files (`logs/log_*_session_*.log`).

## [0.6.0] - 2026-10-19

Phases 24 to 29: Docker in CI, four follow-ups, duplicate questions and non-answers, log, report and paraphrase fixes, then skipped-question text and non-answers in the report. See
[`docs/system-design/29-phase-24-docker-ci-job-design.md`](docs/system-design/29-phase-24-docker-ci-job-design.md),
[`docs/system-design/30-phase-25-container-smoke-test-design.md`](docs/system-design/30-phase-25-container-smoke-test-design.md)
and
[`docs/system-design/31-phase-26-followups-design.md`](docs/system-design/31-phase-26-followups-design.md)
and
[`docs/system-design/32-phase-27-duplicate-questions-design.md`](docs/system-design/32-phase-27-duplicate-questions-design.md)
and
[`docs/system-design/33-phase-28-log-and-report-fixes-design.md`](docs/system-design/33-phase-28-log-and-report-fixes-design.md)
and
[`docs/system-design/34-phase-29-skipped-text-and-non-answer-report-design.md`](docs/system-design/34-phase-29-skipped-text-and-non-answer-report-design.md).

### Security

- The access token no longer appears in uvicorn's access log: `token=` query
  values are masked (`token=***`). A token that was logged before this
  should be rotated. Successful once-a-second state polls are dropped from
  the access log as well.
- The container's access token requirement is kept (no skip-token opt-in) and
  hardened: `GET /` now compares the token in constant time like `/api/*`;
  every response carries `Referrer-Policy: no-referrer`, `nosniff` and
  `X-Frame-Options: DENY`, and `/` and `/api/*` are `Cache-Control: no-store`;
  the page removes `?token=` from the address bar and keeps the token in
  `sessionStorage` for the tab.

### Changed

- Downloaded reports are named `report-<owner>-<repo>_session_<session id>.md`
  (or `.json`) instead of `report-<owner>-<repo>.md`, so two reports for the
  same repository no longer overwrite each other. Characters outside letters,
  digits and `._-` are replaced with `-`, since the name goes into a
  Content-Disposition header. A session with no repository slug is
  `report_session_<id>.md`. `viva report --output` still writes exactly where
  it is told.
- A question skipped as a duplicate now keeps its generated text in the
  database (`qa_records.question_text`), so what was skipped can be checked.
  It is not treated as asked anywhere.
- A `not_attempted` answer makes its category a Topic to Revisit, and the
  report header shows `Not attempted: N` (Markdown and HTML) when N is above
  zero. Weaknesses still list only findings.
- A question whose embedding similarity to an earlier one is in `[0.80, 0.90)`
  is now judged by the model (one call, "do these ask for the same fact?"),
  so reworded duplicates that the 0.90 threshold misses are caught. A failed
  or unsure judge means the question is asked. Costs at most one extra model
  call per candidate in that band; there is no setting to turn it off yet.
- Report strengths and weaknesses are chosen across questions (the first of
  each, then the second of each, up to the cap) instead of the first ten in
  order, so a long session is described by all of it. A finding that is only
  a citation (`simple.c:3-5`) is dropped. `Answered x/y` no longer counts
  questions skipped as duplicates.
- A round of questions that are all duplicates of earlier ones is skipped
  (new status `skipped_duplicate_question`, shown in the report) instead of
  asked, once three questions have been asked; before that the old
  ask-anyway fallback stays. A word-overlap check now runs before the
  embedding check, so a near-verbatim rephrase is caught even when the
  embedding threshold is off.
- An answer that attempts nothing (empty, `x`, `xx`, `idk`, `I don't know`,
  a single letter that is not in the code) is graded `not_attempted` in
  code: no model calls, no follow-up, and no invented weakness. Before, the
  model graded `x` as `incorrect` for some questions, which queued follow-ups.
- Report points are no longer printed with their citation twice, and a point
  cut at the 300-character cap ends with an ellipsis; the feedback prompt
  asks for entries under 200 characters without the path in them.
- The replenishment log says whether the planner ran out or only duplicates
  remained.
- Plan replenishment stops, and the session ends as `QUESTIONS_EXHAUSTED`,
  when the only new items are near-duplicates of questions already asked
  (same category and effective target) instead of asking a small repo the
  same thing again.
- Evaluator citations are validated: `N/A`-style text, or a citation naming a
  file the model was not shown, counts as no citation, so an affected
  partial or incorrect verdict becomes `needs_review` and an uncited
  missed/did-wrong entry is dropped. Reports no longer print
  `(N/A (Not present in the policy file))`, including for sessions already
  stored. The evaluator prompts ask for feedback written about the
  candidate's answer.
- The web UI shows per-file and per-module progress during the analysis
  stage.

### Fixed

- Release notes no longer carry broken relative links: `release.yml` rewrites
  repo-relative links in the extracted CHANGELOG section (`docs/`, `src/`,
  `scripts/`, `.github/`, `README.md`, `CHANGELOG.md`) to absolute links at the
  release tag.

### Added

- `scripts/question_similarity.py`: prints the pairwise embedding and
  word-overlap similarity of one session's asked questions, to calibrate
  `QUESTION_SIMILARITY_THRESHOLD` (still 0.90) from real data.
- `VIVA_ACCESS_TOKEN`: an optional fixed access token (at least 16 URL-safe
  characters, never printed; also turns auth on for a loopback bind).
- `scripts/summarize_retrieval_log.py`: per-category retrieval distance
  summary from the session log, for the Phase 16 `MAX_RETRIEVAL_DISTANCE`
  follow-up.
- A `docker` job in `.github/workflows/tests.yml`: it checks the resolved
  `docker compose config` (with the native `OLLAMA_HOST=http://localhost:11434`
  set, the situation that broke the first container run), builds the image,
  and checks inside it that the static web files, every tree-sitter query
  file and `git` are present in the installed package.
- `scripts/check_compose_config.py` and `scripts/check_image_assets.py`, the
  two checks the job runs, with unit tests that need no Docker.
- Phase 25: a container smoke test as the last steps of that job
  (`scripts/smoke_container.py`). It starts the built image, reads the
  access token from the container log, and checks `GET /`, the static
  files, that `/api/sessions` answers 401 without a token and 200 with one,
  that the server runs as the non-root `viva` user, that `/app/data/viva.db`
  is writable by it, and that the log has no traceback. No Ollama is
  involved, and the token is masked in everything the script prints. See
  [`docs/system-design/30-phase-25-container-smoke-test-design.md`](docs/system-design/30-phase-25-container-smoke-test-design.md).

## [0.5.1] - 2026-10-15

Phase 23: three small fixes from Phase 22's real runs. See
[`docs/system-design/28-phase-23-validation-followups-design.md`](https://github.com/Dhruv0306/viva-cli/blob/v0.5.1/docs/system-design/28-phase-23-validation-followups-design.md).

### Added

- Plan replenishment is now logged at INFO (`Replenished plan for session
  <id>: <old> -> <new> questions`, or `Plan replenishment found no new
  coverage ...`), so it can be observed instead of inferred from question
  counts.

### Fixed

- Ingest now skips vendored Java runtime directories (`JRE`, `jre`, `JDK`,
  `jdk`). A repo bundling a JRE spent minutes ingesting it and got
  questions about the runtime's `default.policy` instead of its own code.
- The report no longer lists a model's "None." (or `N/A`, `None noted`,
  `No weaknesses identified`, and similar) as a strength or weakness. A real
  finding that starts with "None of ..." is kept.

## [0.5.0] - 2026-10-14

Phase 22: the shelved Phase 21 container setup is resumed and validated on
real Docker, `orchestrator.py`'s planning logic is split out, and several
bugs found during that validation are fixed. See
[`docs/system-design/27-phase-22-container-resumption-and-planning-split-design.md`](docs/system-design/27-phase-22-container-resumption-and-planning-split-design.md).

### Added

- Docker support (`Dockerfile`, `docker-compose.yml`): `viva serve` in a
  container, published only on the host's loopback (`127.0.0.1:8000`),
  reaching a host Ollama at `host.docker.internal` by default. Set
  `DOCKER_OLLAMA_HOST` in `.env` to point elsewhere; the native
  `OLLAMA_HOST` is deliberately not passed to the container.

### Changed

- The question ordering and plan-replenishment logic moved from
  `Orchestrator` into a new `viva/planning.py` as pure functions. No
  behavior change.

### Fixed

- Tree-sitter query files (`viva/analyzer/queries/*.scm`) were missing from
  built wheels, so any non-editable install silently fell back to
  line-window extraction for every language. Editable installs were
  unaffected, which is why it went unnoticed.
- `OLLAMA_HOST=0.0.0.0` (what Ollama's docs say to set for the server) made
  viva fail to connect on Windows. A bind-all host is now treated as
  `localhost` when used as the client address.
- `viva doctor` reported a bare model name such as the default
  `EMBEDDING_MODEL=nomic-embed-text` as not pulled, because Ollama lists it
  as `nomic-embed-text:latest`. Bare names now match `:latest`.

## [0.4.0] - 2026-09-26

Phases 18-20 in full. Phase 21 (containerized setup) was scoped, mostly
built, and validated as far as a working container with real browser
and session-creation traffic on real Windows hardware, then shelved
before release -- a scope/priority call, not a technical blocker; see
`docs/plan.md`'s Phase 21 entry and
[`docs/system-design/26-phase-21-containerized-setup-design.md`](docs/system-design/26-phase-21-containerized-setup-design.md)
for the full account, kept as the record of what was found (a Windows
Git CRLF bug, a non-root-container permissions fix, an Ollama
bind-address gap) in case this gets picked back up later. Also includes
a real bug found via actual CI runs on Windows hardware, not caught
locally, while investigating unrelated test flakiness.

### Added

- `viva doctor`: a new, read-only command that checks Ollama is
  reachable and `LLM_MODEL`/`EMBEDDING_MODEL` are actually pulled, with
  a clear `ollama pull ...` fix instruction per missing model. Makes no
  changes to the environment or to `viva start`/`serve`. See
  [`docs/system-design/25-phase-20-serve-hardening-onboarding-design.md`](docs/system-design/25-phase-20-serve-hardening-onboarding-design.md)
  §25.3.
- `viva serve` now caps concurrent live sessions
  (`MAX_CONCURRENT_SESSIONS`, default `5`) -- a request past the cap gets
  HTTP 429. Process-wide, not per-token: there's only one shared access
  token per server process, so "per-token" and "per-process" are the
  same thing here (§25.1). Covers both starting and resuming a session.
- `LICENSE` (MIT). `pyproject.toml`'s `license` field and the README's
  License section, both previously "TBD," now say so too (§23.3).
- `ruff` and `mypy --strict` now run in CI (a new `lint` job,
  independent of the pytest matrix) alongside `pytest-cov`, which adds a
  90% coverage floor to the existing `pytest` run (measured baseline:
  95%). `E501` (line length) is deliberately not enforced yet -- see
  [`docs/system-design/24-phase-19-ci-quality-gates-design.md`](docs/system-design/24-phase-19-ci-quality-gates-design.md).

### Security

- `viva serve`'s access-token comparison now uses `hmac.compare_digest`
  instead of `!=`. Defense-in-depth, not a response to a demonstrated
  exploit -- see
  [`docs/system-design/23-phase-18-dependency-auth-hygiene-design.md`](docs/system-design/23-phase-18-dependency-auth-hygiene-design.md)
  §23.2.

### Fixed

- A session's answer timer could be charged for the app's own SQLite
  write latency, not just the person's actual answering time:
  `record_question_asked()`/`record_answer()` each do a real
  `UPDATE` + `commit()` (fsync on commit), and neither was excluded from
  the timer the way every LLM call already was. SQLite commit-fsync
  latency spikes are well documented on Windows specifically, which is
  where this surfaced (a real CI run showed a single unexcluded commit
  eating most of a 0.6s window) rather than on faster local dev
  hardware. Both calls now excluded, matching the LLM-call exclusions
  already in place.
- `requirements.txt` was missing `fastapi`, `uvicorn`, and
  `prompt_toolkit` entirely, even though `pyproject.toml` always listed
  them as base dependencies -- the README's own documented
  `pip install -r requirements.txt` path left `viva serve` (and the CLI's
  live-answer input) unrunnable. `httpx2` (Pydantic's actively maintained
  `httpx` fork, Starlette's preferred `TestClient` dependency) was
  similarly missing from this file's dev/test section. See §23.1 and,
  for a real-world correction found while fixing this (`httpx2` was
  initially misdiagnosed as a typo for `httpx` -- it wasn't), §23.9.
- 32 `except` blocks in `cli.py` now explicitly suppress exception
  chaining (`raise typer.Exit(...) from None`) rather than relying on
  implicit behavior -- same clean-CLI-error intent as before, now
  explicit rather than merely working by convention (§24.1.3).
- Three `zip()` calls over parallel sequences that must match in length
  (Chroma query/get results in `indexer/store.py`, the two vectors in
  `orchestrator.py`'s cosine-similarity helper) now pass `strict=True`,
  so a length mismatch raises loudly instead of silently truncating
  (§24.1.3).
- Two unused local variables removed (`orchestrator.py`,
  `test_orchestrator.py`) -- one was vestigial (`monkeypatch` already
  handles restoration), the other a leftover assignment whose call is
  kept for its side effect.

## [0.3.0] - 2026-09-19

Everything closing out a September 2026 external panel review
(`docs/system-design/19-panel-review-findings-2026-09.md`): Phases
14-17 in full, plus two real bugs found via actual timed sessions
against real repos while validating them (not caught by the test suite)
-- full write-ups in the phase design docs referenced below.

### Security

- Fixed a `git clone` URL validation gap: a crafted `repo_url` could
  satisfy the old validation regex while resolving to a different host
  under actual URL parsing, letting `GITHUB_TOKEN` be sent to the wrong
  host, and nothing restricted the URL scheme to `{https, ssh}` before
  it reached `git clone`, leaving an unrestricted git transport
  reachable from user input. See
  [`docs/system-design/19-panel-review-findings-2026-09.md`](docs/system-design/19-panel-review-findings-2026-09.md)
  §19.4.2/§19.4.3 and
  [`docs/system-design/20-phase-14-security-hardening-design.md`](docs/system-design/20-phase-14-security-hardening-design.md).
- Fixed a stored XSS in `viva serve`'s session list: a session's
  `repo_url` was rendered via `innerHTML` instead of `textContent`, so
  a crafted value would execute in the browser of anyone viewing the
  list (§19.5.1).
- `viva serve` now requires a shared-secret access token on every
  `/api/*` request once bound to a non-loopback address (e.g.
  `--host 0.0.0.0`) -- the default, loopback-only case is unaffected.
  A follow-up fix closed a real gap found during manual testing of
  this: the page shell at `/` was embedding the real token into every
  response regardless of whether the request already supplied it,
  letting anyone who loaded the bare URL read the token straight out of
  the page source and use it for every subsequent `/api/*` call. See
  [`docs/system-design/21-phase-15-serve-authentication-design.md`](docs/system-design/21-phase-15-serve-authentication-design.md).
- Added an instruction-injection boundary to all four LLM system
  prompts (question generation, architecture questions, answer
  classification, feedback): retrieved code and the candidate's own
  spoken answer are now explicitly described as data to reason about,
  never instructions to follow, even if phrased as one -- closing a gap
  where a candidate could plant a comment in their own repo (or say
  something in an answer) attempting to talk the grader into marking
  any answer correct. Confirmed live against the real configured model
  with a deliberately adversarial docstring and a deliberately wrong
  answer (`not_attempted`, not `correct`). See §19.1.1.

### Added

- A retrieval-quality distance filter: a retrieved code chunk whose
  distance from the query exceeds `MAX_RETRIEVAL_DISTANCE` (default
  `0.85`, informed by real session data across three repos and six
  question categories, not a guess) is dropped, and a question left
  with nothing well-grounded to ask about is skipped rather than asked
  anyway. Every retrieval now logs its outcome (category, topic,
  module, file, fetch/filter counts, min/max distance) for
  diagnosability. See §19.1.2/§19.6.2 and
  [`docs/system-design/22-phase-16-grading-integrity-observability-design.md`](docs/system-design/22-phase-16-grading-integrity-observability-design.md).
- CLI logging hygiene: `httpx`/`httpcore`'s per-request trace and the
  retrieval-quality log line above no longer print to the live session
  terminal -- both were flooding the question/answer UI, one line per
  Ollama call and one per question. Redirected to a per-day file
  instead (`logs/log_<YYYY_MM_DD>.log`), with a 3-day retention sweep
  at CLI startup. Not a removal -- the trace still has real debugging
  value, it's just off-screen during an actual session now.

### Fixed

- `duration_minutes=0` sent to `viva start` or the web API no longer
  silently falls back to the configured default; `0` and negative
  values are now rejected outright (§19.3.1).
- A malformed `repo_url` is now rejected before a session row is
  persisted, instead of surfacing several layers downstream (§19.5.2).
- A follow-up question to an architecture question was silently losing
  its architecture topic, collapsing every such follow-up -- regardless
  of which of the five real topics (overview/pipeline/security/
  integration/concurrency) its parent was actually about -- into one
  generic, always-identical retrieval query. Found live: 5 of 14
  questions in one real session came back as literal duplicates.

## [0.2.0] - 2026-09-13

Phase 13 (architecture-tier questions) plus three real-world fixes found
while validating it against timed sessions, and a CI change.

### Added

- Architecture-tier questions: the `architecture` category is now spread
  across an extensible set of topics (system overview, pipeline/data
  flow, security boundaries, external integrations, concurrency) instead
  of a single guaranteed slot, each capable of holding more than one
  question. Every architecture-topic question is asked ahead of the
  other four categories in a session, rather than interleaved with them
  from question one -- previously `architecture` shared a system prompt
  with `implementation_detail` that demanded exact-function-level
  specificity, so real architecture questions came out reading like "why
  did you use this particular line of code" instead of "how does X flow
  through Y."
- The question budget now scales with each session's own chosen
  duration (roughly one question per two minutes) instead of a flat
  default, and a session that gets answered faster than expected has its
  plan extended rather than ending early with real time still on the
  clock. An explicit `MAX_QUESTIONS` still overrides this regardless of
  session duration, for anyone who wants a fixed count.
- CI now tests Python 3.11, 3.12, and 3.13 across both Ubuntu and
  Windows -- one Python version at a time (each version's two-OS pair
  runs in parallel with itself, but the next version doesn't start until
  the current one finishes).

### Changed

- Widened `rich` from `>=13.7,<14.0` to `>=13.7,<16.0` (Dependabot).
- Widened `pytest` (dev extra) from `>=8.0,<9.0` to `>=8.0,<10.0`
  (Dependabot).
- Bumped `actions/checkout` from `v4` to `v7` and `actions/setup-python`
  from `v5` to `v7` in `tests.yml` and `release.yml` (Dependabot).

### Fixed

Three real-world bugs found via actual timed sessions against real
repos (not caught by the test suite) while validating the duration-based
question budget above -- full write-up in
`docs/system-design/18-phase-13-architecture-tier-questions-design.md`
§18.7-§18.8:

- The question budget was being derived from the server process's
  global default duration at startup, not the duration actually chosen
  for an individual session -- a 5-minute session picked in the browser
  could still plan a 30-minute-sized set of questions.
- `.env.example` shipped `MAX_QUESTIONS` set explicitly (uncommented),
  so the standard "copy the example file" setup step silently opted
  every fresh install out of duration-based scaling entirely, with
  nothing indicating why.
- There was no logging configuration anywhere in the codebase -- even
  after the two fixes above, there was no way to see from outside the
  process what duration or question-budget decision a session had
  actually made.

## [0.1.0] - 2026-09-11

First tagged release. Everything below shipped incrementally across
Phases 0-12 (see `docs/plan.md` for the phase-by-phase build order and
`docs/system-design/` for the design doc behind each one); this entry
groups it by what it does rather than when it landed.

### Added

**Core pipeline**
- Clone and sample a GitHub repo (up to 500 files, representative
  sampling across modules for larger projects), analyze it into a
  project-level architecture summary via map-reduce, and index it for
  retrieval using AST-based code chunking (tree-sitter) and local
  embeddings -- no external API calls anywhere in this path.
- Grounded question generation: a three-pass coverage planner produces
  questions cited against real file/function locations, not generic
  prompts.

**The viva session itself**
- A live, timed Q&A loop (`viva start`) with a countdown that only
  counts answering time -- LLM generation and evaluation latency are
  explicitly excluded from the clock at every call site that needs it.
- Adaptive follow-up questions on weak answers, bounded by a
  configurable depth.
- Grounded evaluation: every "you missed this" or "this was wrong"
  verdict cites the specific code it's based on; criticism that isn't
  grounded in the actual repo is discarded rather than shown.
- Crash-resumable sessions (`viva resume`) -- session state persists
  continuously, including answer-time already spent.

**Reporting and session management**
- Structured per-question feedback (summary, what went well, what was
  missed, what was wrong) and a full session report in Markdown, JSON,
  or HTML (`viva report`).
- `viva list` and `viva cleanup` (retention-based, matching NFR7) for
  managing sessions and their indexed data over time.

**Voice I/O, CLI and browser**
- Speak your answers and have questions read aloud, entirely local
  (faster-whisper for transcription, Piper for synthesis) -- opt-in via
  `VOICE_ENABLED=true`, with `viva voice setup` to pre-pull both models.
- The same voice mode in "viva room" (see below): a per-browser-session
  toggle, spoken questions played back as audio, and spoken answers
  captured via raw PCM (not a lossy codec) and transcribed for review
  before submitting -- never auto-submitted sight-unseen.
- Automatic fallback to typed input at every point voice can fail
  (silence, an unavailable model, a hardware error) -- voice mode
  degrades gracefully rather than blocking the session.

**"viva room" -- the browser interface**
- `viva serve` runs a local FastAPI server exposing the same
  start/resume/list/report/cleanup operations as the CLI, plus the live
  question/answer loop, fronted by a single static HTML+JS page with no
  frontend framework or build step.
- A two-column report view with session metadata in a sticky sidebar
  alongside the report body, rather than one long centered column.

### Fixed

A representative sample of real-world bugs found via actual hardware/
browser testing (not just mocked unit coverage) rather than assumed
away -- full write-ups live in the relevant design doc's own
"real-world bugs found during testing" section:
- An incompatible-GPU crash in the STT engine, fixed by forcing CPU
  inference rather than relying on automatic hardware selection.
- A missing live countdown during voice recording in the CLI, and a
  mismatched (non-live) one in the browser -- both now match the
  typed-input experience.
- Voice answers being submitted before there was any chance to review
  or correct a misheard word.
- A packaging bug caught while setting up this release: the built wheel
  silently dropped `viva/web/static/*` entirely, which would have made
  `viva serve` unusable for anyone installing this package for real
  (as opposed to an editable dev install, which reads straight from
  the source tree and never exercised this path).

### Known limitations

- Early build stage -- see `docs/plan.md`. Not yet ready for general
  use.
- Web voice mode requires a secure context (HTTPS or `localhost`) in
  the browser; this is a platform restriction, not something this
  project can route around.
- No license has been chosen yet (`pyproject.toml`'s `license` field is
  a placeholder).
