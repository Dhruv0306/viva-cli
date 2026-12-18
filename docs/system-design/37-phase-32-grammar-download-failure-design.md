# System Design Reference -- Part 37: Phase 32 Grammar Download Failure

> Part of the full system-design reference. See `README.md` in this folder
> for the complete set of parts. Implementation design for `docs/plan.md`
> Phase 32. Written against `main` at commit `7e53aff` (Phase 31 merged).

## 37.1 What happened

In a Docker run on 2026-10-22, `docker compose down -v` had removed the
`tree_sitter_cache` volume. The first Java file tried to download its
grammar from GitHub and the download failed (`Failed to fetch manifest ...
parsers.json: io: unexpected end of file`). Every following Java file tried
the download again and failed again: 14 files at about 20 seconds each, so the
analysis stage took about 6 minutes (05:31 to 05:37). The whole repo fell back
to line-window extraction, and the only trace was 14 WARNING tracebacks.

## 37.2 Root causes (read from the code and reproduced)

Reproduced with an empty cache and an unreachable network: four Java files
gave four failed downloads and four full tracebacks. The 20 second hang was
not reproduced (a refused connection fails at once); how long one attempt
takes depends on how the connection fails.

1. **No memory of a failure.** `analyze_file` calls `get_parser(language)` per
   file. When the grammar is not cached, `get_parser` downloads it, and a
   failed download is not remembered, so every file pays for it again.
2. **A download failure is recorded as a parse failure.** The `except
   Exception` in `analyze_file` treats `DownloadError` like malformed source.
   `AnalysisStats.parse_failures_by_language` would read `java: 14`, which
   says the code is bad when the environment is.
3. **The fallback is never shown.** `AnalysisStats` is saved in the profile and
   `AnalysisStats.summary_note()` exists, but nothing calls it and
   `report.py` never reads the stats. `viva analyze` prints a generic count
   only. The transparency note `docs/design.md` section 8.1 describes ("N files
   fell back to line-window chunking") reaches no user.
4. **The grammar is fetched at run time at all.** The image ships no grammars,
   so a volume wipe, a first run, or a flaky network all trigger the download
   in the middle of a user's analysis.

## 37.3 Decisions

### 37.3.1 Preflight once per analysis run, scoped to the run

`analyze_repo` collects the languages its sampled files need and calls a new
`ensure_grammars()` once before the loop:

- Languages already in `downloaded_languages()` need nothing, and no network
  call is made.
- The rest are fetched with one `download([...])` call.
- If that call fails, each language still missing is probed once with
  `get_parser`. That is instant for a package version that ships its grammars
  (so such a version is not wrongly marked unavailable) and fails fast
  otherwise. After the first `DownloadError` in the probe the remaining
  languages are marked unavailable without another attempt, so a failing
  network costs at most one extra failed attempt. The marks last for **this
  run only**. The probe assumes a package version either bundles all of its
  grammars or none; a mixed version could have a later language marked
  unavailable after an earlier one failed.
- One WARNING line is logged, with the first line of the error and the
  languages affected. The traceback is logged at DEBUG.

**Why not a process-wide memory of failed languages.** `viva serve` is
long-lived. One transient failure remembered for the process would degrade
every later session until a restart. The memory lives in the run.

**Mid-run failure.** A grammar that disappears after the preflight (the cache
deleted while running) raises `DownloadError` in `analyze_file`; `analyze_repo`
adds that language to the run's unavailable set and logs once, so the rest of
the files fail fast too.

### 37.3.2 A download failure is not a parse failure

`analyze_file` catches `DownloadError` before the general `except Exception`.
The file falls back to line-window with `grammar_unavailable=True` and no
`parse_error`, so `parse_failures_by_language` stays about source code only.
The general path (real parse errors, traceback at WARNING) is unchanged.
`DownloadError` is looked up with `getattr` because `requirements.txt` allows
`tree-sitter-language-pack` from 0.7, and an older release may not export it.

### 37.3.3 Show it

- `AnalysisStats.grammar_unavailable_by_language` (new, defaults to empty, so
  profiles saved before this change still load) counts the files.
- `AnalysisStats.grammar_note()` returns "N file(s) used line-window extraction
  because the tree-sitter grammar for java could not be downloaded", or `None`.
- `viva analyze` prints it under the Parse method line; the orchestrator adds
  it to the "Analysis" stage detail, which both the CLI and the web UI show.
- The report gets a new field, `Report.analysis_notes` (default empty, so the
  JSON gains one key and nothing is removed). It renders as an `Analysis:` line
  under the header in Markdown and as an `Analysis` row in HTML.
  `load_analysis_notes(session)` reads the saved profile defensively: a
  missing, deleted (retention) or unreadable profile gives no note, never an
  error, because the report is a read of persisted state and must still work.
  `ReportBuilder` stays pure; the CLI and the web route call the loader.

### 37.3.4 Bake the grammars into the image

The Dockerfile downloads every language in `languages.py` at build time into
`/home/viva/.cache/tree-sitter-language-pack` (the build runs as root, so
`HOME` is set to the `viva` user's for that step) and chowns it. The language
list comes from a new `supported_language_keys()` in `languages.py`, so the
image cannot drift from the allowlist.

Measured in the authoring sandbox: all 11 languages download in 0.8 seconds,
the `libs` directory is 22 MB, and with a populated cache and the network
blocked a Java file parses to AST with no error. A `bundles` directory of the
same size (the downloaded archives) sits beside `libs`; with it deleted, every
supported language still loaded offline, so the image drops it.

- **Volume interaction (the open point).** `docker-compose.yml` still mounts
  the `tree_sitter_cache` volume over the same path. Docker copies image
  content into a new, empty named volume the first time it is mounted, so
  after `docker compose down -v` the baked grammars should come back with the
  volume. This was **not** verified (no Docker in the authoring sandbox).
  Separately, a volume that already exists from an earlier run holds whatever
  it holds and shadows the image: until it is removed, the baked grammars are
  not used and a missing language is fetched at run time, which the preflight
  now makes fail fast instead of slowly. If either check fails, the cleaner fix
  is to drop the volume from `docker-compose.yml`: the grammars then always
  come from the image, and nothing a volume wipe can remove. That is a
  separate decision and is not made here.
- **A package upgrade** starts a new cache directory, because the path contains
  the package version (`v1.22.1`).
- **CI.** `scripts/check_image_assets.py` also calls `get_parser` for every
  supported language, and the CI step runs it as user `viva` with `--network
  none`, so a missing baked grammar fails the build instead of the first
  user's run.

Phase 34 (design doc 39) later removed the volume: a non-empty one hides
the baked grammars, as tested above.

Baking helps Docker only. A native install still downloads on first use, which
is why 37.3.1 to 37.3.3 are needed regardless.

## 37.4 Not changed

- No new `Config` field.
- Languages outside the allowlist, files with no extractable units, and real
  parse errors behave as before.
- No retry or backoff for the download. One attempt per run is the policy; the
  user can run again.

## 37.5 Tests and real-world validation

Unit tests (written to fail before the code): the preflight makes one download
call and no network call when everything is cached; a failed download marks
only the missing languages unavailable and logs once without a traceback;
probing stops after the first `DownloadError`; the run's unavailable set is not
shared between runs; a grammar lost mid-run is tried once; a download failure
is not counted as a parse failure while a real parse error still is; stats,
profile round trip (old profiles load), `grammar_note`; the Analysis stage
line, `viva analyze` output, and the report in Markdown, HTML and JSON through
the CLI and the web route; the loader tolerating a missing, corrupt or
older profile; `supported_language_keys()` matches the language map; the image
check script reports a missing grammar and does not pass vacuously; the
Dockerfile bakes the grammars for the runtime user.

Real runs (not unit-testable): see the verification list in the Phase 32
hand-over: Docker with a wiped volume and the network blocked, a native run
with the network blocked, and the CI `docker` job.

## 37.6 What this cannot verify

- **That the baked grammars survive the named volume.** Needs Docker: see the
  volume point in §37.3.4. The CI `docker` job proves the grammars are in the
  image (user `viva`, no network); it does not start a container with a volume.
- **The 20 second hang.** Only the retry-per-file and traceback-per-file
  behavior was reproduced. A real run with the network blocked or a truncated
  response is the check.
- **Native Windows.** The preflight is the same code path, but only a real
  `viva analyze` on Windows with the network blocked shows the console note.

## 37.7 Implementation notes

Full suite 1029 passed, 1 skipped in the authoring sandbox, also with
`VIVA_ACCESS_TOKEN` set; `ruff` and `mypy` clean. With every timestamp forced
equal, the same four retention tests fail on `main` before this phase and after
it (they need real time gaps), so that run shows no difference.

Failing first: the new analyzer and report tests failed at import (the module
and function did not exist yet); the four tests in the CLI, web, orchestrator
and `viva analyze` suites failed on their assertions; the four image-check
tests failed. The two "no note when nothing fell back" tests pass on both
sides, by design.

- **Four commits, bisect-safe.** Design, analyzer fail-fast, report and
  console, then Docker. Each leaves the suite passing.
- **The exact Dockerfile `python -c` line was run in the sandbox** against a
  clean `HOME` (exit 0, 22 MB), then the image check's grammar function was run
  offline against that cache (no problems) and against an empty cache (a
  problem per language, naming the cache directory and the cause).
- **`ReportBuilder` stays free of I/O.** `load_analysis_notes()` is the one
  function that reads a file.
- **Found after the first delivery, on pack 1.15.8.** Run against the author's
  native install (`tree-sitter-language-pack` 1.15.8, not the 1.22.1 the sandbox
  used), `download()` returns a count with the network down and leaves the
  cache empty, so the preflight reported success. The per-file fallback still
  made the run fail fast (one attempt, one warning), but the preflight is now
  checked against the cache instead of the return value, so the warning comes
  from the preflight on every version.
- **Found in the first real report run.** The Markdown `Analysis:` line was
  placed before the indented coverage notes, so a note such as "6 questions
  planned but not reached" read as a child of `Analysis` instead of `Answered`.
  Coverage notes now come first and the `Analysis:` line follows them. The HTML
  report was not affected (coverage notes have their own list there).

