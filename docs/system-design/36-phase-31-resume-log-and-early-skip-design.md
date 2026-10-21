# System Design Reference -- Part 36: Phase 31 Early Skip and Resume Log

> Part of the full system-design reference. See `README.md` in this folder
> for the complete set of parts. Implementation design for `docs/plan.md`
> Phase 31. Written against `main` at commit `86f20eb` (Phase 30 merged).

Phase 30's logs, read on a real Docker session (2026-10-20, `throttle4j`,
resumed at question 11), showed where the duplicate machinery wastes work and
one place a session was invisible in its own log. Two fixes are built; a third
candidate is written up here and deliberately not built (§36.4).

## 36.1 What the logs and the database showed

- **39 candidates rejected for 20 questions asked.** By layer: 33 word
  overlap, 4 embedding, 2 judge.
- **13 of the 39 were identical to a question already asked**, and one
  candidate was rejected 6 times. The skipped rows in the database show the
  pattern: "which specific constructor is invoked for the `SLIDING_WINDOW_LOG`
  algorithm?" was generated, word for word, for six different plan items
  (`q_03`, `q_05_f1`, `q_12`, `q_42`, `q_43`, `q_44`); the `throttle4j-core`
  and `throttle4j-spring` packaging question for five; "default value of
  `enabled`" and "what does `getIfAvailable()` return" twice each.
- **Why they came back.** A duplicate that lost to a novel candidate in a
  round stayed pending, and the next round generated it again with the same
  text. Only a round in which *every* candidate was a duplicate skipped them
  (Phase 27 §32.3). Each retry cost a model call and an embedding call.
- **Resume was invisible.** The Docker log showed `POST .../resume`, and the
  session file showed a burst of 10 embedding calls (the cache re-seeded from
  the 10 questions already asked), but nothing in the session's own log said a
  resume had happened or where it picked up.

## 36.2 Skip a duplicate the round it is rejected, once 3 are asked

In the live loop, the duplicates that ranked ahead of the question that was
actually chosen are now marked `skipped_duplicate_question` immediately (with
their generated text, Phase 29) instead of staying pending, **when at least 3
questions have been asked**. Previously only an all-duplicates round skipped
them. The decision of what counts as a duplicate is unchanged (word overlap,
embedding at 0.90, the judge in 0.80 to 0.90).

- **The floor stays 3.** Below it a rejected duplicate stays pending and is
  retried, and if nothing else is left it is asked anyway (Phase 27 §32.3). A
  test pins that the retry still happens below 3.
- **Judge-flagged candidates are skipped early too.** A judge false positive
  therefore loses a plan item permanently, which an all-duplicates round
  already did. The judge logging added in Phase 30 is how such cases are
  found; §36.4 is about reducing them.
- **The assumption, stated.** Skipping early assumes a rejected candidate
  would be rejected again. The logs support it for the dominant case
  (identical text regenerated); a plan item whose next generation would have
  produced a genuinely different question is now lost. The floor and the
  session's replenishment (new plan items are still generated when the queue
  empties) bound the damage.
- Effect: the same questions are asked, with fewer model and embedding calls
  per session, and the session reaches "nothing new left" sooner.

## 36.3 A resumed session says so

`Orchestrator._resume` logs one INFO line, to the session's own file and the
console: `Resuming session <id> from status <status>: N question(s)
answered, M pending, S of D answer-seconds used` and, when an interrupted
question was requeued, `, K unanswered question(s) requeued`. It is the first
line after the interruption, so the file shows where two runs join and what
state the second started from.

## 36.4 Considered, not built: more contrast in the judge prompt

**The case.** One of the judge's seven calls in that session, similarity
0.831, said "same fact" for:

- candidate: "What specific value is used for the `algorithm` when calling
  `RateLimiter.builder()` in the `rateLimiter` bean method?"
- earlier: "Which specific algorithm is instantiated when
  `algorithm(Algorithm.TOKEN_BUCKET)` is called?"

These ask for different facts (the value passed to `.algorithm()`, which is
`properties.getAlgorithm()`, against the class the builder constructs). The
candidate is in the database as `q_16`, skipped. A real question was lost.

**Why it happens.** The judge prompt gives one contrast: a function's return
type against the formula it computes. The model matched on shared words
(`algorithm`, `RateLimiter.builder()`) and did not generalize that "the same
function or call can have several distinct facts".

**What the change would be.** More contrastive pairs in
`SAME_QUESTION_SYSTEM_PROMPT`: the value passed to a method against what that
method returns; an argument against the class instantiated; a default value
against where it is read; the guard condition against the value it guards.
No code change, no new tests beyond the existing prompt assertions.

**Why it is not built yet.**
- **One example is not a sample.** Seven judge calls produced one apparent
  mistake. A prompt tuned to that case could make the judge more reluctant to
  say "same" and let genuine repeats through; the cost of that is a repeated
  question, the cost of the current mistake is a lost one, and neither is
  large.
- **It cannot be tested offline.** Whether `gemma4:e4b` follows the added
  examples is a property of the model; the unit tests cannot show it.
- **What would settle it:** a few more sessions' worth of judge lines
  (`Select-String "Paraphrase judge"`), read for "same fact" verdicts on
  questions that are different facts. If more than one in a handful are wrong,
  change the prompt and compare on the next run.

## 36.5 Testing and exit criteria

Tests that fail against the code before them: a rejected duplicate is skipped
in the round it is rejected once 3 are asked and its text is kept, and the
generator is called once for it; a judge-flagged duplicate is skipped early
and judged once, not once per round; the resume line reports the state it
resumes from and mentions a requeued question. A test pins that below 3 asked
a duplicate is still retried (generated twice) and asked anyway. Full suite,
`ruff` and `mypy` clean, also with every timestamp forced equal and
`VIVA_ACCESS_TOKEN` set. No new `Config` field.

## 36.6 What this cannot verify

- **That early skipping loses nothing it should not.** The check is a real
  session: compare the skipped rows (their texts are now stored) with the asked
  questions, as in the Phase 30 run.
- **The saving in model calls.** Counted by the number of `/api/chat` and
  `/api/embed` lines in a session log before and after; not measured here.

## 36.7 Implementation notes

Full suite 983 passed, 1 skipped in the authoring sandbox, also with every
timestamp forced equal and `VIVA_ACCESS_TOKEN` set; `ruff` and `mypy` clean.
Four of the new tests fail against the code before them (early skip, judge
early skip, and the two resume-line tests); the early-skip log test and the
floor test pass on both, the first because an all-duplicates round already
logged the same message and the second because it pins behavior that must not
change.

- **The test helper counts generation calls.** `_run_scripted_session` now
  records one entry per call to `generate_question`, on `ui.generated_ids`,
  which is how "generated once, not once per round" is asserted.
- **Two commits, one file.** The resume line and the early skip both touch
  `orchestrator.py`; they were committed separately so either can be dropped.
- **Not measured:** the saving. A session log's `/api/chat` and `/api/embed`
  line counts, before and after, are the measure (§36.6).

