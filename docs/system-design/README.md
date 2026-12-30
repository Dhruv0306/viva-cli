# System Design Reference

This folder is the detailed reference record behind `../design.md` (the
canonical, build-facing design). Read `../design.md` first if you're
building; come here when you need the reasoning behind a decision, or the
history of what was tried and rejected along the way.

- **[01-resolved-decisions.md](01-resolved-decisions.md)** — the four
  design decisions with the most alternatives considered: file-sampling
  strategy, structured-output reliability approach, and ground-truth
  grounding for evaluation, including the post-validator refinements to
  each.
- **[02-iteration-log.md](02-iteration-log.md)** — the four architecture
  iterations (naive → state machine → component boundaries → post-review
  fixes), each with the specific problems found that forced the next
  revision. Read this to understand *why* the design has the shape it does,
  not just what the shape is.
- **[03-final-architecture.md](03-final-architecture.md)** — the fully
  detailed version of the architecture: component diagram, state machine,
  data contracts, timing model, storage, failure handling, interfaces, and
  non-functional notes. Kept consistent with `../design.md`; that file is
  the trimmed, build-facing version of this one.
- **[04-open-questions.md](04-open-questions.md)** — product/design
  questions not yet resolved, as distinct from decisions already made in
  Part 1.
- **[05-repo-lifecycle-and-language-coverage.md](05-repo-lifecycle-and-language-coverage.md)**
  — tree-sitter fallback chunking for unsupported/unparseable files, Chroma
  collection keying and staleness, resume-vs-changed-repo behavior, and the
  concrete NFR7 retention policy. Added in response to external design
  review.
- **[06-cli-contract-and-profile-scaling.md](06-cli-contract-and-profile-scaling.md)**
  — the full `viva` CLI command contract (args, flags, exit codes,
  including the previously-undocumented `viva list`), and the recursive
  hierarchical-reduce fallback for Project Profile generation on repos
  with many modules. Added in response to a second external design review.
- **[07-llm-model-pressure-test-results.md](07-llm-model-pressure-test-results.md)**
  — results of the `LLM_MODEL` pressure-test harness
  (`scripts/pressure_test_llm_model.py`), closing
  `04-open-questions.md` item 5: accuracy, classification stability, and
  citation-compliance rate across candidate models (N=10 repetitions per
  sample), which is what `gemma4:e4b`'s default selection is based on.
- **[08-phase-3-analyzer-design.md](08-phase-3-analyzer-design.md)** — the
  Phase 3 Analyzer implementation design: tree-sitter dependency choice,
  the query-per-language extraction mechanism, the `ProjectProfile`
  unification decision, and the golden-repo fixture strategy for the
  hierarchical-reduce path.
- **[09-phase-4-indexing-design.md](09-phase-4-indexing-design.md)** — the
  Phase 4 Indexer/RAG implementation design: why chunk text is re-extracted
  at `INDEXING` rather than threaded from `ANALYZING`, the chunk/metadata
  schema, the `EmbeddingClient` interface, and Chroma collection keying
  and reuse.
- **[10-phase-5-questiongen-design.md](10-phase-5-questiongen-design.md)**
  — the Phase 5 QuestionGen implementation design: the FR12 coverage-plan
  distribution algorithm, the FR13 just-in-time grounded generation flow,
  the query-reformulation + test-path-filter resolution of open question
  #6, and the explicit Phase 5/6 boundary around FR14/FR15 (follow-ups and
  live duplicate tracking are session-state concepts owned by Phase 6).
- **[11-phase-6-session-loop-design.md](11-phase-6-session-loop-design.md)**
  — the Phase 6 Session Loop implementation design: the SQLite session
  schema, the Orchestrator's `start`/`resume` flow, the
  `ClassificationProvider` seam that lets FR14 follow-ups be built for
  real now while staying inert until Phase 7's Evaluator exists, the
  design.md §7 time-budget collapse logic, and known limitations
  (mid-answer timeout interruption, resume scope before `IN_PROGRESS`).

- **[12-phase-7-evaluator-design.md](12-phase-7-evaluator-design.md)** —
  the Phase 7 Evaluator implementation design: retiring the single
  `evaluate_answer` call in favor of a two-call `classify_answer`/
  `generate_feedback` split, the `VectorStore.get_by_ids` addition needed
  to reconstruct ground-truth context from persisted chunk IDs, the
  single-worker-thread-plus-queue backgrounding model (not a thread per
  answer), the four-state `eval_status` model, and how
  `FINALIZING_EVALS`/`viva resume` guarantee no completed evaluation work
  is lost (NFR3).

- **[13-phase-8-report-design.md](13-phase-8-report-design.md)** — the
  Phase 8 Report implementation design: why `ReportBuilder` is a lazy,
  on-demand reader invoked by the `viva report` CLI command rather than
  something the Orchestrator builds during a live session, the
  strengths/weaknesses/topics-to-revisit aggregation rules (including how
  `needs_review` records are excluded from rollups but still surfaced
  individually), the single-`Report`-dataclass Markdown/JSON dual-render
  approach, and the `SUMMARIZING` state's new integrity-check role.

- **[14-phase-9-polish-design.md](14-phase-9-polish-design.md)** — the
  Phase 9 Polish implementation design: an audit of `plan.md`'s Phase 9
  list against what Phases 0–8 already shipped (config validation,
  resume support, and bad-URL/timeout error handling all already done),
  narrowing real scope to `viva cleanup` (NFR7); the survivor-based
  Chroma-collection reference-counting decision (no session still
  pointing at a collection may have it deleted out from under it); and
  why `updated_at`, not `created_at`, is the retention clock.

- **[15-phase-10-web-ui-design.md](15-phase-10-web-ui-design.md)** — the
  Phase 10 Web UI implementation design: `viva serve`, a local FastAPI
  server fronted by a single static HTML+JS page exposing the same
  start/resume/list/report/cleanup operations as the CLI, plus the live
  question/answer loop; the `WebSessionUI`/`queue.Queue` bridge that lets
  `Orchestrator.start()`/`.resume()` keep blocking on
  `SessionUI.read_answer()` from a background thread instead of an HTTP
  request thread, with `Orchestrator` itself unchanged; and the later
  rename from viva-web to viva room alongside its visual redesign.

- **[16-phase-11-voice-io-design.md](16-phase-11-voice-io-design.md)** —
  the Phase 11 Voice I/O implementation design: the faster-whisper/Piper
  engine choices and why the browser's native `SpeechRecognition` API was
  rejected as non-local, the `VoiceIO` thin-interface component and its
  lazy-import testing seam, the `record()`/`transcribe()` split that lets
  spoken answering time count toward the clock while STT/TTS compute is
  excluded (correcting an earlier plan to pause the countdown instead),
  and the CLI-first scope with web UI voice deferred to a follow-up phase.

- **[17-phase-12-web-voice-io-design.md](17-phase-12-web-voice-io-design.md)** —
  the Phase 12 Web Voice I/O implementation design: bringing Phase 11's
  voice mode to "viva room", the server-side-Piper-synthesis and
  raw-PCM-AudioWorklet-capture decisions, the two new endpoints and why
  no per-session backend state was needed for a per-session toggle, and
  the `AnswerTimer` locking fix for the first genuinely cross-thread
  `excluding()` call.

- **[18-phase-13-architecture-tier-questions-design.md](18-phase-13-architecture-tier-questions-design.md)**
  — the Phase 13 Architecture-Tier Questions design: splitting the single
  `architecture` category into an extensible set of topics (overview,
  pipeline, security, integration, concurrency) each capable of multiple
  questions, a separate architecture-tier system prompt permitting
  component/module-level specificity instead of exact-function-level, the
  `phase`-keyed ranking fix that makes architecture questions clear
  before other categories every time the plan is re-ranked (including on
  replenishment), and deriving `max_questions` from session duration with
  live-loop replenishment instead of ending early on `QUESTIONS_EXHAUSTED`.

- **[19-panel-review-findings-2026-09.md](19-panel-review-findings-2026-09.md)**
  — findings from a September 2026 external panel review of the live
  codebase (not just the design docs), grouped by reviewer persona: a
  git-clone URL validation gap that reaches `GitPython`'s `clone_from`
  unchecked, a related `GITHUB_TOKEN` exfiltration path via a tail-anchored
  regex bypass, a stored XSS in the session list's `innerHTML` usage, the
  `serve` command's no-auth-by-default posture, a prompt-injection boundary
  gap between retrieved repo content and system instructions, and the
  `duration_minutes` falsy-zero/negative-value bug. Nothing in it has been
  fixed yet — it's a findings record to turn into a patch series.

- **[20-phase-14-security-hardening-design.md](20-phase-14-security-hardening-design.md)**
  — the Phase 14 implementation design: why §19.4.2, §19.4.3, and §19.5.2
  collapse into a single `validate_repo_url()` replacing `_repo_slug()`
  rather than three separate checks, the new
  `InvalidParametersError(OrchestratorError)` subtype for §19.3.1
  following the existing three-subtype pattern, the exact
  `web/app.py`/`cli.py` exception-to-status-code wiring, why
  `duration_minutes` gets explicit validation instead of a Pydantic
  `Field` constraint (422 vs. this API's documented 400 contract), the
  `web/static/app.js` `textContent` fix for §19.5.1, and the full test
  plan and bisect-safe patch ordering.

- **[21-phase-15-serve-authentication-design.md](21-phase-15-serve-authentication-design.md)**
  — the Phase 15 decision doc for §19.4.1 (`viva serve` has no auth).
  Recommends a shared-secret bearer token, generated per invocation,
  required on `/api/*` only when the bind address isn't loopback — the
  default case is untouched. Weighs and rejects a warning-only flag
  (doesn't actually stop deliberate access) and a full login system
  (solves a multi-user problem this tool doesn't have). Traces every
  network call in `app.js` to identify the three places a token needs
  wiring in (the central `api()` helper, one raw `fetch()` for question
  audio, and two `<a href>` report-download links that can't carry a
  header and need the query-string form instead). Needs sign-off on the
  recommendation before implementation starts.

- **[22-phase-16-grading-integrity-observability-design.md](22-phase-16-grading-integrity-observability-design.md)**
  — the Phase 16 design for §19.1.1/§19.1.2/§19.6.2. Finds that the
  thin-retrieval-detection and retrieval-quality-logging findings are
  one mechanism (both read the `distance` value `VectorStore.query()`
  already returns), and that the "redistribute the question budget"
  behavior already exists in `orchestrator.py`'s live loop — it just
  wasn't under test. Recommends shipping the distance filter disabled
  by default in one patch (no textbook-correct threshold exists without
  real data) and setting a real default in a follow-up patch informed
  by that logging. For the instruction-injection boundary, finds the
  fix is one paragraph added to each of four system prompts, not a new
  delimiter scheme, since the existing `[CODE_CONTEXT]`-style labeled
  sections already provide the structural boundary — and is explicit
  that whether a model actually resists an injection is a question CI
  can't answer, only prompt-content presence can be asserted
  automatically.

- **[23-phase-18-dependency-auth-hygiene-design.md](23-phase-18-dependency-auth-hygiene-design.md)**
  — the Phase 18 implementation design: `requirements.txt` is missing
  `fastapi`/`uvicorn`/`httpx2` entirely, breaking the README's own
  documented install path for `viva serve` and its test suite; a
  `hmac.compare_digest` hardening for the Phase 15 token-comparison
  middleware; and the decision to add an MIT `LICENSE` file, the one
  genuine decision in the phase rather than a mechanical fix. §23.9
  documents a real-world correction found during validation: `httpx2`
  in `pyproject.toml` was originally (wrongly) flagged as a typo for
  `httpx` — it's actually Pydantic's maintained fork and was already
  correct as written.

- **[24-phase-19-ci-quality-gates-design.md](24-phase-19-ci-quality-gates-design.md)**
  — the Phase 19 implementation design: real `ruff`/`mypy`/`pytest-cov`
  runs against the codebase (not estimated), grounding every decision in
  measured numbers — 760 `ruff` findings (696 of them `E501`, deliberately
  excluded rather than forcing a mass reformat; the remaining 64 fixed as
  part of this phase), 85 `mypy --strict` errors (3 are a missing-stub
  config gap for optional voice deps, 82 real but tracked via named
  per-module overrides rather than bulk-fixed here), and a 95% coverage
  baseline. Corrects two mistaken assumptions in `plan.md`'s original
  Phase 19 entry along the way (§24.6, §23.9's `httpx2` lesson almost
  repeated).

- **[25-phase-20-serve-hardening-onboarding-design.md](25-phase-20-serve-hardening-onboarding-design.md)**
  — the Phase 20 implementation design: two corrections to `plan.md`'s
  original rate-limiting bullet found by checking `SessionRegistry`
  directly rather than trusting the bullet's own wording (there's only
  one shared token per `viva serve` process, so "per-token" isn't a real
  dimension; `len(self._sessions)` never shrinks, so the cap has to
  track `thread.is_alive()`, not dict size) — plus `viva doctor`, a new
  read-only diagnostic command, whose Ollama-reachability check turned
  up a real finding: a connection refused and a connection timeout raise
  two different, differently-wrapped exception types from the same
  `ollama.Client.list()` call.

- **[26-phase-21-containerized-setup-design.md](26-phase-21-containerized-setup-design.md)**
  — **Shelved (2026-09-24, not being pursued right now — Dhruv's call,
  not a technical blocker; the actual `Dockerfile`/`docker-compose.yml`/
  `entrypoint.sh`/`.gitattributes` have been removed from the repo).
  Left as the historical record below.** The Phase 21 implementation
  design, decided: `viva serve` only,
  external Ollama (no GPU passthrough to own). States its own limit up
  front — no Docker in the authoring environment, so the Dockerfile/
  compose content was a best-effort design, not a verified one, unlike
  Phases 18-20. What *is* verified directly: `OLLAMA_HOST`'s
  `localhost` default doesn't resolve inside a container,
  `viva serve`'s `127.0.0.1` default isn't reachable via Docker's port
  mapping (and interacts cleanly with Phase 15's existing auth — binding
  `0.0.0.0` already requires a token, no new code needed), `git` isn't
  in `python:3.11-slim` by default, and `tree-sitter-language-pack`
  downloads grammars on first use into a cache that needs its own
  volume mount. §26.11 covers two things implementation itself turned
  up that the draft design missed: a non-root user would have crashed
  the container on startup over a permissions issue, fixed with a
  root-then-drop-privileges `entrypoint.sh`; and `gosu` got swapped for
  plain `su` since its `apt-get` availability couldn't actually be
  checked. Still needs real Docker validation before `plan.md`'s
  `Verified` line gets written.

- **[27-phase-22-container-resumption-and-planning-split-design.md](27-phase-22-container-resumption-and-planning-split-design.md)**
  — the Phase 22 design: two unrelated items bundled the way Phases 14/18
  were. Part A resumes Phase 21 (§26.13's shelving) with no redesign —
  restores the removed Docker artifacts and finishes the three exit
  criteria that were still open at shelving time. Part B is panel-review
  finding §19.2.2 (`orchestrator.py`'s planning/ranking logic is getting
  large enough to warrant its own module): splits `_rank_pending_items`/
  `_replenish_plan`'s pure logic into a new `viva/planning.py`, keeping
  every existing `Orchestrator` method name as a thin delegate so
  `test_orchestrator.py`'s direct calls/monkeypatches of `_select_next_item`
  /`_replenish_plan` keep working unchanged — a maintainability refactor
  with the full test suite passing unchanged as its regression check,
  not a behavior change.

- **[28-phase-23-validation-followups-design.md](28-phase-23-validation-followups-design.md)**
  — the Phase 23 design: three small fixes from Phase 22's real runs. Adds
  vendored Java runtime directories (`JRE`, `JDK`) to ingest's exclusion
  list, drops "None"-style non-findings from the report's strengths and
  weaknesses (keeping a real finding that starts "None of ..."), and logs
  plan replenishment so it can be observed instead of inferred. No new
  `Config` field.

- **[29-phase-24-docker-ci-job-design.md](29-phase-24-docker-ci-job-design.md)**
  -- the Phase 24 design: a `docker` CI job that checks the resolved
  `docker compose config`, builds the image and verifies the installed
  package inside it (static web files, tree-sitter query files, `git`),
  guarding the bugs Phase 22 only found by running Docker by hand. Does not
  start the container. No new `Config` field.

- **[30-phase-25-container-smoke-test-design.md](30-phase-25-container-smoke-test-design.md)**
  -- the Phase 25 design: the `docker` CI job starts the built container,
  reads the access token from its log and checks the web server (HTTP
  status and token behavior), the process owner and the data directory,
  with no Ollama involved. No new `Config` field.

- **[31-phase-26-followups-design.md](31-phase-26-followups-design.md)**
  -- the Phase 26 design: keep and harden the container's access token
  (§27.7 decision), stop plan replenishment at near-duplicates, per-file
  progress during analysis, and evaluator citation validation with a
  retrieval-log summarizer. No new `Config` field.

- **[32-phase-27-duplicate-questions-design.md](32-phase-27-duplicate-questions-design.md)**
  -- the Phase 27 design: what the Phase 26 full run showed about repeated
  questions and graded non-answers, a word-overlap layer and a skip policy
  for duplicates, a similarity calibration script, a deterministic
  non-answer check, and report and log fixes. No new `Config` field.

- **[33-phase-28-log-and-report-fixes-design.md](33-phase-28-log-and-report-fixes-design.md)**
  -- the Phase 28 design: masking the access token in uvicorn's log, report
  findings chosen across questions, a model judge for paraphrased duplicate
  questions. No new `Config` field.

- **[34-phase-29-skipped-text-and-non-answer-report-design.md](34-phase-29-skipped-text-and-non-answer-report-design.md)**
  -- the Phase 29 design: keep the generated text of skipped duplicate
  questions, and surface non-answers in Topics to Revisit and the report
  header. No new `Config` field.

- **[35-phase-30-session-logs-and-duplicate-logging-design.md](35-phase-30-session-logs-and-duplicate-logging-design.md)**
  -- the Phase 30 design: one log file per session named
  `log_<date>_session_<id>.log`, and a file-only `viva.duplicates` logger that
  records every duplicate decision and paraphrase-judge verdict. No new
  `Config` field.

- **[36-phase-31-resume-log-and-early-skip-design.md](36-phase-31-resume-log-and-early-skip-design.md)**
  -- the Phase 31 design: skip a duplicate question the round it is rejected
  once 3 are asked, an INFO line when a session is resumed, and a written-up
  candidate (judge prompt contrast) that is deliberately not built. No new
  `Config` field.

- **[37-phase-32-grammar-download-failure-design.md](37-phase-32-grammar-download-failure-design.md)**
  -- the Phase 32 design: one grammar download attempt per analysis run, a
  download failure no longer counted as a parse failure, the fallback shown in
  the console and the report, and the grammars baked into the Docker image.
  No new `Config` field.

- **[38-phase-33-grammar-pack-2x-compatibility-design.md](38-phase-33-grammar-pack-2x-compatibility-design.md)**
  -- the Phase 33 design: one import point for `tree-sitter-language-pack`
  so the analyzer, the Docker bake step and the image check run on both the
  1.x and the 2.x API. No new `Config` field.

- **[39-phase-34-drop-grammar-cache-volume-design.md](39-phase-34-drop-grammar-cache-volume-design.md)**
  -- the Phase 34 design: remove the `tree_sitter_cache` volume now that the
  image bakes the grammars in (a non-empty volume hides them), and make the
  compose check fail if one is mounted there. No new `Config` field.

- **[40-phase-35-bounded-question-plan-design.md](40-phase-35-bounded-question-plan-design.md)**
  -- the Phase 35 design (proposed): why a one-file repo still plans 10
  questions, and how to bound the plan by distinct content with one shared
  "same question" rule, `testing_strategy` only when tests exist, and an
  architecture quota that scales with source size. No new `Config` field.

- **[41-phase-36-docs-rewrite-design.md](41-phase-36-docs-rewrite-design.md)**
  -- the Phase 36 design (proposed): a reader's guide, `docs/guide/`, and
  README, `design.md` and `CONTRIBUTING.md` rewrites for a 2nd or 3rd-year
  B.Tech CSE reader, with the design documents kept as the record. Docs only.

- **[42-phase-37-ollama-host-diagnosis-design.md](42-phase-37-ollama-host-diagnosis-design.md)**
  -- the Phase 37 diagnosis stage: why a wrong or slow Ollama host failed
  differently at analysis and at indexing, what the code guarantees about where
  `OLLAMA_HOST` comes from, the competing explanations (including a cold model
  load that the host change was confounded with), and the experiment that
  separates them. No fix chosen yet.

See also: `../requirements.md` (functional/non-functional requirements)
and `../plan.md` (phased build plan).
