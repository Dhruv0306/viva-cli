# System Design Reference -- Part 34: Phase 29 Skipped-Question Text and Non-Answers in the Report

> Part of the full system-design reference. See `README.md` in this folder
> for the complete set of parts. Implementation design for `docs/plan.md`
> Phase 29. Written against `main` at commit `981232e` (Phase 28 merged).

Two small fixes from the Phase 28 verification run (2026-10-18). Two further
items proposed alongside them (INFO logs for each rejected duplicate and each
judge verdict) were declined for now, so the judge's behavior is still not
observable in the log; see §34.4.

## 34.1 What the run showed

- **Skipped rows carry no text.** All 17 rows a real session skipped as
  `skipped_duplicate_question` had `question_text = NULL`, because the
  generated text was only ever stored when a question was actually asked.
  A database query for "what did the loop skip?" returned ids and nothing
  else, so it was impossible to check whether anything skipped was in fact a
  different question.
- **A non-answer vanished from the report's summary.** A session with 2 of 6
  questions graded `not_attempted` (the Phase 27 deterministic path) reported
  "Weaknesses: none noted" and "Topics to Revisit: none noted". Topics to
  Revisit counted only `partial` and `incorrect`, which was harmless while the
  model mislabelled `x` as `incorrect`, and misleading once a non-answer is
  graded `not_attempted` every time.

## 34.2 Store the generated text of a skipped duplicate

`SessionStore.mark_item_status()` gains an optional `question_text`. When the
live loop skips a round of duplicates it passes each candidate's generated
text, so the row records what was skipped, not only that something was.

Nothing else reads that text as if the question had been asked:
`_already_asked_question_texts()` (the `[AVOID_REPEATING]` list and the
word-overlap check) and `_seed_embedding_cache()` (resume) both filter on
status `asked` or `answered`, and a test pins that a skipped text does not
enter either. Report rows for skipped questions are unchanged; the text is for
inspection by query.

## 34.3 A non-answer is a topic to revisit

Two changes in the report, for classification `not_attempted`:

- the question's category is counted in **Topics to Revisit**, alongside
  `partial` and `incorrect`, because it is a topic the candidate did not
  address;
- the header gains **Not attempted: N** (Markdown and HTML; JSON already has
  `classification_counts`), shown only when N is above zero.

Deliberately not changed: the Weaknesses section still lists only findings,
and a non-answer produces none, so it can still read "none noted". A weakness
sentence about an answer that was never given would be invented text, which
Phase 27 removed on purpose.

## 34.4 Declined for now

INFO-level logs for each rejected duplicate (reason, similarity, candidate and
matched question) and for each judge verdict were proposed and not taken. The
consequence is stated so it is not forgotten: after §34.2, the *skipped* texts
can be read from the database, but there is no record of which layer rejected
them, and no record of judge calls that answered "different". Whether the
paraphrase judge (Phase 28) is catching what the 0.90 threshold misses, or
what it says about the repeated `algorithm` questions seen in that run, stays
unanswerable until that logging exists.

## 34.5 Testing and exit criteria

Tests that fail against the code before them: the store keeps the text when
given and leaves it alone when not; the loop records the text of every skipped
candidate; a skipped text is excluded from the avoid-list and the resume
cache; `not_attempted` adds its category to Topics to Revisit once per
category; the header line appears in Markdown and HTML only when needed.
Full suite, `ruff` and `mypy` clean, also with every timestamp forced equal
and `VIVA_ACCESS_TOKEN` set. No new `Config` field.

## 34.6 Implementation notes

Full suite 942 passed, 1 skipped in the authoring sandbox, also with every
timestamp forced equal and `VIVA_ACCESS_TOKEN` set; `ruff` and `mypy` clean;
the new tests fail against the code before them (3 in the store and loop, 3 in
the report). No new `Config` field.

- **`mark_item_status()` stays one method.** The text is an optional argument,
  so the two other callers (`skipped_no_grounding`, `skipped_time_collapse`)
  are unchanged, and passing no text leaves an existing one alone.
- **Not verified on real data:** that the report on the original 2-of-6 session
  now lists its categories. The unit tests build the same shape; the next real
  run is the check.
- **Still open from §34.4:** which layer rejected a duplicate, and what the
  judge answered, is not logged.

