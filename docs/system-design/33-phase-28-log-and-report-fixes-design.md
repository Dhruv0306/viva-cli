# System Design Reference -- Part 33: Phase 28 Log, Report and Paraphrase Fixes Design

> Part of the full system-design reference. See `README.md` in this folder
> for the complete set of parts. Implementation design for `docs/plan.md`
> Phase 28. Written against `main` at commit `8299743` (Phase 27 merged).

The second full run (two Docker web sessions, 2026-10-18) confirmed Phase 27
on a larger repo and exposed a security problem in the container log, three
problems in how the report is assembled, and the paraphrase gap that the
Phase 27 calibration predicted.

## 33.1 What the runs showed

- **Phase 27 worked.** `viva-cli-test-c` ended after 9 questions instead of
  14 ("only near-duplicates remain, 14 candidate items dropped").
  `throttle4j` skipped 28 duplicates over a long session.
- **The access token was in the log.** uvicorn prints every request line,
  and the UI loads `/?token=<secret>` and downloads reports with
  `&token=<secret>`. Phase 26's "never printed" held for viva's own message
  and not for uvicorn's access log. The same log was dominated by the UI's
  once-a-second state poll.
- **The report summarized the first few questions only.** `throttle4j` had 12
  incorrect answers, but all 10 weaknesses came from 3 of them, and all 10
  strengths from 3 correct answers. The section cap took the first 10
  findings in question order, so later questions never appeared.
- **A bare citation appeared as a strength** (`simple.c:3-5`, alone).
- **"Answered 25/56"** counted 28 skipped duplicates as questions, which
  reads as 31 missed.
- **Paraphrased questions still got through**: the same
  `metricsProvider.getIfAvailable()` fact three times, the
  `FixedWindowLimiter` constructor twice. The Phase 27 calibration predicted
  this: reworded duplicates scored 0.80 to 0.88, below the 0.90 threshold,
  while the best pair of different questions scored 0.887.

## 33.2 The access token stays out of the log

`viva/web/logging_filters.py`: `AccessLogFilter` on the `uvicorn.access`
logger. It masks the value of any `token=` query parameter
(case-insensitive, other parameters kept) and drops *successful* state-poll
requests (`GET /api/sessions/<id>/state` with status 200). A failed poll is
kept, because that is information. `viva serve` passes uvicorn its own
default logging config with this filter added to a copy, so nothing else
about the log format changes. No new setting.

The cleanup the user should do separately: a token that appeared in a log
should be rotated. That is an operational step, not code.

## 33.3 Report: three fixes

1. **Findings are chosen across questions, not first-come.** Findings are
   grouped per question; selection takes the first finding of each question
   in order, then the second of each, and so on until the section cap (10),
   skipping case-insensitive duplicates. Within one question the order is
   unchanged. A question with one finding is no longer crowded out by an
   earlier question with six.
2. **A finding that is only a citation is not a finding.** A strength or
   weakness consisting solely of a path with an optional line range
   (`simple.c:3-5`) is dropped, like the existing "None." filter.
3. **The denominator counts real questions.** Questions skipped as
   `skipped_duplicate_question` were never put to the candidate, so
   `answered/total` excludes them; the coverage note still says how many were
   skipped.

## 33.4 A judge for the paraphrase gap

The embedding threshold (0.90) cannot be lowered without false positives
(Phase 27, §32.11). The overlap between "different" and "paraphrased" pairs
is exactly what a language model can adjudicate and a similarity score
cannot.

- **When.** After the lexical and embedding checks have *not* flagged a
  candidate, find its nearest asked question by embedding. If that
  similarity is in the band `[0.80, QUESTION_SIMILARITY_THRESHOLD)`, ask the
  model whether the two questions ask for the same fact. Below 0.80 the pair
  is different enough that the call is not made.
- **The call.** `LLMClient.same_question(a, b) -> bool | None`, a new
  non-abstract method (so every existing subclass and test double is
  unaffected; the base returns `None`, meaning "unknown"). The prompt asks
  whether an answer that fully satisfies one question would also satisfy the
  other, and requires a JSON `{"same_fact": true|false}`.
- **Failure is not a duplicate.** `None`, an error, or unparseable output
  means the question is asked. A broken judge must never shorten a session.
- **Cost, stated.** At most one extra model call per generated candidate in
  the band, made in the part of the loop the answer timer excludes. On a
  small repo (every question about one file) this is most candidates; on a
  large one it is few. There is no off switch: a setting would be a new
  `Config` field and a change to every test that builds one. Adding one is
  the first thing to do if the cost turns out to matter.
- **Same consequences as any duplicate.** A flagged candidate is deferred
  behind a novel one; if every candidate in a round is flagged and at least
  three questions have been asked, they are skipped (Phase 27, §32.3).

## 33.5 Testing and exit criteria

Each item adds tests that fail against the code before it. The log filter is
also tested through uvicorn's real logging configuration, not only as a unit.
The judge is tested with scripted vectors whose cosine similarity is known,
for: judge says same, judge says different, similarity below the band (judge
not called), similarity above the threshold (judge not called), and judge
failure. Full suite, `ruff` and `mypy` clean. No new `Config` field.

## 33.6 What this cannot verify

- **The judge's accuracy.** Whether the local model reliably separates a
  true paraphrase from two different facts about the same file is a property
  of the model. The unit tests prove the plumbing and the failure behavior,
  not the judgment. The next real run is the check: look for repeated facts
  in the question list, and for questions skipped that were in fact different.
- **The report fixes on real data** beyond the two reports that exposed them.

## 33.7 Implementation notes

Tests that fail against the code before them: the log filter (10, including
one through uvicorn's real logging configuration), the report (9), the judge
(13 across the orchestrator and the LLM client). Full suite 933 passed, 1
skipped in the authoring sandbox, and also with every timestamp forced equal
and `VIVA_ACCESS_TOKEN` set, the two environment differences that broke
earlier phases on the author's Windows machine. `ruff` and `mypy` clean. No
new `Config` field.

- **`test_cli_serve.py`** asserted `uvicorn.run` was called with exactly
  `(app, host, port)`; it now checks those and that the access logger has the
  filter.
- **Selection order changed on purpose.** With several findings per question,
  the report lists the first of each question before the second of any; with
  one finding per question the order is as before.
- **The judge is fail-open and has no off switch** (§33.4). If the extra call
  proves costly on a real run, the change is a `Config` field plus the test
  fixtures that build one.
- **Not reproduced:** the token in the log was read from the user's pasted
  log, not provoked here; the filter is tested through uvicorn's real logging
  configuration instead.

