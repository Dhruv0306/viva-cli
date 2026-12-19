# System Design Reference -- Part 40: Phase 35 Bound the Question Plan by Distinct Content

> Part of the full system-design reference. See `README.md` in this folder
> for the complete set of parts. Design for `docs/plan.md` Phase 35. Written
> against `main` at v0.7.0. **Status: decisions D1 to D5 agreed on 2026-12-19
> (D1 with the architecture carve-out below); implemented in patches 0087 to
> 0091; the real runs in §40.5 are the remaining check.**

## 40.1 What happened

Phase 27's calibration run on `viva-cli-test-c` (a 13-line file holding one
function) showed that a session still plans 10 questions, including
categories the code cannot support. That backlog item was recorded but never
diagnosed. This section diagnoses it.

The planner (`questiongen/planner.py::build_coverage_plan`) was run on two
synthetic profiles built with the test helpers in
`tests/test_questiongen_planner.py`: one source file of 380 bytes with no
tests (the shape of `test-c`), and a small repo with three source files and
two test files. The real `test-c` profile was not used, so the findings below
are about the shape, not a replay of that session.

Three separate causes showed up.

**F1. File-level items repeat module-level items on single-file modules.**
With a large budget, the one-file repo planned 17 items. `q_15` to `q_17`
(`implementation_detail`, `tech_choice_rationale`, `error_handling`, all
targeting `src/hello.py`) ask about exactly the code that `q_06` to `q_08`
already target at module level. Phase 26 taught replenishment that these are
the same question (`planning.py::_dedup_key`, §31.2), but the initial plan
never uses that rule, so the two parts of the system disagree about what
"the same question" means.

**F2. `testing_strategy` is planned for a repo with no tests.** `q_09` is
`testing_strategy` targeting `src` because `build_coverage_plan` falls back to
the largest source module when no test directory exists (written for
co-located tests such as Go's `*_test.go`). The fallback also fires when there
are no tests at all. The Analyzer already knows the difference:
`test_coverage_present = any(f.is_test for f in sampled_files)`
(`analyzer/__init__.py`), and it is saved in the profile.

**F3. The architecture quota ignores repo size.** Pass 1 gives every one of
the five architecture topics a slot, and Pass 1.5 gives every topic a second
one. On the one-file repo that is 10 architecture questions about a file the
size of a tweet. Phase 13 chose this on purpose (§18.2) and noted that the
extra round might need a knob (the comment above Pass 1.5 in `planner.py`).

## 40.2 Principle: bound by distinct targets, never by a guess

`rank_pending_items` carries the lesson of Phase 6 (§11.9): a one-time,
pessimistic decision made at the start of a session permanently starves it.
A plan bounded by an estimate of how many questions "deserve" asking would
repeat that mistake.

This phase is different in kind. It removes only plan items that **cannot say
anything new**:

- items whose target is, by the Phase 26 rule, the same code as an item
  already planned (F1);
- items for a category the profile has no material for (F2);
- repeated architecture rounds when there is too little code for a topic to
  have a second angle (F3).

A repo with content to ask about loses nothing. The plan can still end early,
and replenishment still ends the session as `QUESTIONS_EXHAUSTED` when the
planner runs out (§31.2). The rule is "never pad", which `build_coverage_plan`
already promises in its docstring; the code simply did not keep the promise
for these three cases.

## 40.3 Decisions

### D1. One definition of "the same question"

Move `_dedup_key` out of `planning.py` into `questiongen/planner.py` as the
public `question_identity()`, with a helper `single_file_modules(profile)`.
`build_coverage_plan`'s internal `_add` rejects a per-module or file-level
item whose identity is already in the plan. `planning.py` imports both, so the
planner and replenishment cannot drift apart. Fixes F1.

**Carve-out: architecture items are not checked against the identity.** The
planner allows several questions per topic on purpose (the Pass 1.5 extra
round, §18.2), tracked by an occurrence count in `_add`. Applying the identity
there would silently remove the extra round. Replenishment keeps its own
topic-level rule for architecture items, because it compares against questions
already asked, not against a plan being built.

`planning.py` already imports from `viva.questiongen`, so the dependency
direction does not change.

### D2. `testing_strategy` needs tests

When `profile.test_coverage_present` is false, no `testing_strategy` item is
planned. When it is true, behaviour is unchanged, including the co-located
fallback. Fixes F2. The flag is a fact the Analyzer computed, not a new
heuristic.

### D3. Scale the architecture quota with the amount of source

Let `S` be the number of sampled files that are not tests. Only files in
modules `_is_source_module` accepts are counted; if none qualify, all
non-test files are counted, mirroring the existing fallback.

| `S` | Architecture topics planned | Extra round (Pass 1.5) |
|---|---|---|
| 0 (profile lists no sampled files) | all five, unchanged | yes, unchanged |
| 1 | `overview`, `pipeline` | no |
| 2 or 3 | all five | no |
| 4 or more | all five | yes, unchanged |

Row 0 matters: when a profile carries no file list there is nothing to scale
by, so behaviour stays as it is today. Most existing planner tests build
profiles that way and must keep passing unchanged.

The thresholds are module constants in `planner.py`
(`_SINGLE_FILE_TOPICS`, `_EXTRA_ARCH_ROUND_MIN_FILES = 4`). They are **not**
calibrated against real data yet; §40.5 is how they get checked. For two or
three files the topics `security`, `integration` and `concurrency` may have
nothing to ground against. That is already handled at ask time by the
retrieval distance filter (`SKIPPED_NO_GROUNDING`, with the skipped slot
redistributed), so the plan does not try to predict it.

### D4. No new setting

No `Config` field, no environment variable. A new field means a ripple through
every test that builds `Config()` (a standing project rule), and the numbers
are not known well enough to expose. If calibration shows one value does not
fit, revisit as a setting then.

### D5. The decision is logged

`build_coverage_plan` logs one INFO line per plan: source file count, whether
tests exist, number of architecture topics, whether the extra round ran, and
the resulting item count. Earlier phases left behaviour unobservable and had
to add logging afterwards (Phase 30), so this one starts with it.

## 40.4 Expected effect

Traced by hand through the passes, then confirmed with a throwaway prototype
of D1 to D3 (not committed). The first three rows matched exactly; the tests
below pin them:

| Profile | `max_questions` | Before | After |
|---|---|---|---|
| One source file, no tests | 10 | 10 (5 topics, 3 per-module, 1 `testing_strategy`, 1 repeated `overview`) | 5 (`overview`, `pipeline`, 3 per-module) |
| Same | 20 | 17 | 5 |
| Three source files and tests | 10 | 10, the last a repeated `overview` | 10, the last a file-level item |
| A repo with four or more source files and tests (`throttle4j` is expected to be one; its profile was not inspected for this document) | any | the full plan | unchanged |

A scratch run of the existing suite against that prototype gave 1044 passed
and 2 failed. Both failures are in `tests/test_questiongen_planner.py`
(`test_pass_3_fills_remaining_slots_with_file_level_items_when_modules_run_out`
and `test_pass_3_prefers_largest_files_first`). Each uses a three-source-file
profile with a budget that assumes the extra architecture round runs. Under D3
three files get no extra round, so those tests are adjusted (four or more
files, or a smaller budget) in the patch that changes the quota. They are
expectations about the old quota, not about a behavior worth keeping.

## 40.5 Tests and real-world validation

Unit tests, each confirmed failing against `main` before the fix:

1. One source file, no tests, budgets 10 and 20: no `testing_strategy`,
   architecture topics exactly `{overview, pipeline}`, no repeated identity,
   5 items. (Fails F1, F2 and F3 today.)
2. Property check: for several profiles, no two planned non-architecture
   items share a `question_identity`. Using the fixtures under
   `tests/fixtures/golden_repos/` needs a profile built without an LLM; if
   that is not possible the property runs on synthetic profiles instead.
   Also: the plan for a ceiling of N is a prefix of the plan for any larger
   ceiling (§40.8).
3. `testing_strategy` is absent when `test_coverage_present` is false and
   present when it is true, including the co-located-tests case.
4. The extra architecture round is absent at `S = 3` and present at `S = 4`;
   `S = 0` behaves as before.
5. Planner and replenishment agree: after a one-file plan is fully asked,
   `compute_replenished_plan` returns `None`, so the session ends
   `QUESTIONS_EXHAUSTED`.
6. The INFO line is emitted with the expected fields.

Real run (the only check of the thresholds): a session on
`viva-cli-test-c` and one on `throttle4j`. Compare the plan size in the
session log with §40.4. `throttle4j` must be unchanged; check its source file count and test presence first, since this document assumes both. If a mid-sized repo
now feels under-asked, that is evidence against `S = 4`, and the number moves.

## 40.6 Known limit

A very large single file has plenty to ask about, but D1 treats its file-level
and module-level items as one question, so it is planned for at most the
per-module categories. This matches what replenishment has done since Phase
26, so no behaviour is lost after the first window; it is the first window
that changes. Asking several questions about different parts of one big file
needs chunk-level targeting, which is a different feature. Recorded, not
built.

## 40.7 Not changed

- `rank_pending_items` and every runtime ordering rule.
- The semantic and paraphrase duplicate checks.
- `max_questions` and how it is derived from the duration.
- Retrieval, grounding and the distance filter.
- The 5 categories and the 5 topic names.

## 40.8 Upgrade compatibility and prefix stability

Plan item ids are positional (`q_01`, `q_02`, ...). A resumed session reloads
its stored items and does not re-plan, so resume is safe. Replenishment does
re-plan, and skips items whose id is already stored. For a session created
before this phase and replenished after it, an id can now name a different
item. The worst case is slightly different replenishment that still ends in
`QUESTIONS_EXHAUSTED`; nothing crashes and no schema changes. A test replenishes
against stored rows from an old-style plan to confirm that.

Replenishment also depends on a plan for a larger ceiling starting with the
same items as the plan for a smaller one. D1 to D3 keep that true because they
depend only on the profile, never on `max_questions`. A test asserts it, so a
later change cannot break it quietly.

## 40.10 Implementation notes

Details that came up while building, recorded so the design matches the code:

- **D2 follows the Analyzer's flag, not the directory name.** A repo with a
  `tests/` directory whose sample happens to hold no test file has
  `test_coverage_present` false and gets no `testing_strategy` item. With no
  sampled test file there is no test chunk to ground against anyway.
- **D3 counts source modules only.** Files under `docs/`, `scripts/` and the
  like do not raise the count; an all-non-source repo counts every non-test
  file, the same fallback the planner uses for `source_module_names`.
- **Log line.** `Question plan sized by content: source_files=%s tests=%s
  architecture_topics=%d extra_round=%s items=%d`, with `source_files=unknown`
  when the profile lists no sampled files.
- **Adjusted tests.** The two Pass 3 tests that assumed the extra round at
  three source files now use the baseline budget; no other existing test
  changed.

## 40.9 Implementation sequence and release

Each patch keeps the full suite, `ruff` and `mypy` green. Behavior changes
ship with a test that was shown failing on the previous patch.

| Patch | Content |
|---|---|
| 0086 | This design update and the plan entry (docs only) |
| 0087 | Refactor, no behavior change: `single_file_modules()` and `question_identity()` public in `planner.py`; `planning.py` imports them |
| 0088 | D1: the planner rejects duplicate non-architecture identities; prefix-stability test |
| 0089 | D2: `testing_strategy` only when `test_coverage_present` |
| 0090 | D3 and D5: scaled architecture quota, the INFO log line, the two adjusted tests |
| 0091 | Docs: Phase 35 marked implemented, `CHANGELOG` Unreleased entry |

Then the real runs in §40.5. The release is **v0.8.0**: a user-visible change
in planning behavior is a minor bump while the project is on 0.x. It is cut
after the real runs pass, not before. Phase 36 is docs only and does not hold
it back; its changes ship in the next release.
