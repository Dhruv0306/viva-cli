# System Design Reference -- Part 41: Phase 36 Docs for a 2nd or 3rd-Year B.Tech CSE Reader

> Part of the full system-design reference. See `README.md` in this folder
> for the complete set of parts. Design for `docs/plan.md` Phase 36. Written
> against `main` at v0.7.0. **Status: D5 (the checker) and the order of work
> (§41.4) agreed on 2026-12-19; D1 to D4 and D6 are still to be confirmed
> before any page is written.** Docs only; no application code changes except
> the checker.

## 41.1 Why

The documentation grew as an engineering record: 39 numbered design documents
(about 12,000 lines), a 1,070-line `plan.md`, and a README that assumes the
reader already knows the vocabulary. That record is valuable and stays. What is
missing is a way in for a student who has finished the usual coursework (data
structures, OS, DBMS, networks, some software engineering) and wants to read
this codebase, run it, and learn from it.

What a reader meets today, from reading the README and the design documents:

- The README uses RAG, tree-sitter, embeddings and map-reduce analysis in the
  feature list without defining them.
- The design documents refer to each other by phase and section number
  (for example `§10.7`, `§31.2`) as their main vocabulary. They are written for
  someone who already knows why each phase happened.
- The README's install steps say `git clone https://github.com/<your-username>/viva-cli.git`,
  a placeholder where the real URL is `https://github.com/Dhruv0306/viva-cli`.
- There is no page that follows one request from the GitHub URL to the report.

## 41.2 Audience

**Assumed:** can read Python; knows lists, dicts, trees, graphs, hashing;
knows what a process, thread and file are; has written SQL; has used git and a
terminal; has seen HTTP at course level.

**Explained on first use, in plain words:** large language model (LLM), prompt,
embedding, vector similarity, vector database, retrieval-augmented generation
(RAG), abstract syntax tree and tree-sitter, chunking, map-reduce as used here,
Ollama and local inference, WebSocket, speech-to-text and text-to-speech,
container and volume.

Each explanation is two or three sentences and ties back to something from
coursework where one exists (cosine similarity as the angle between vectors;
the question timer as a state machine; the session store as a small schema
with a foreign key).

## 41.3 Decisions

### D1. Add a reader's path; keep the record

A new `docs/guide/` folder is the way in. The 39 design documents, `plan.md`
and `CHANGELOG.md` are not rewritten. They gain a short "how to read these"
note and links to the guide. Rewriting history would destroy the reasoning it
exists to preserve.

### D2. The guide, nine pages

Each page has the same five parts: what problem this stage solves; the
concepts you need; how it works here, with one diagram; where the code lives
(real file and function names); and two or three "check yourself" questions.
A page stays under about 250 lines.

| Page | Covers |
|---|---|
| `00-concepts.md` | Glossary and the ideas above, with the whole pipeline in one diagram |
| `01-one-session-end-to-end.md` | Follow one GitHub URL to a finished report |
| `02-ingest.md` | Clone, filter, sample files |
| `03-analyze.md` | tree-sitter, chunks, map-reduce, the Project Profile |
| `04-index-and-retrieval.md` | Embeddings, the vector store, grounding, the distance filter |
| `05-question-planning.md` | Coverage plan, categories, duplicates, replenishment (written against Phase 35) |
| `06-session-loop.md` | State machine, timer, follow-ups, the Orchestrator |
| `07-evaluation-and-report.md` | Grading against code, citations, non-answers, the report |
| `08-running-it.md` | Ollama, `.env`, CLI, `viva serve`, voice, Docker, tests |

### D3. Rewrite these in place

- **README:** shorter and in this order: what it is, a short "concepts you
  need" box linking to `00-concepts.md`, a working quick start, the guide,
  then the existing reference material. The placeholder clone URL is fixed.
- **`docs/design.md`:** a glossary link and a reading order at the top, and the
  reason for each major choice before its details.
- **`CONTRIBUTING.md`:** the phase workflow (design document, failing test, fix,
  real run) explained as a workflow, with the reasons, for someone new to it.

### D4. Every claim is checked against the code

Each guide page is written from the source at the commit, not from the older
design documents, and every file path and symbol it names must exist. This
follows the project rule that coverage and behaviour claims are verified, not
assumed. Where a design document and the code disagree, the code wins and the
disagreement is reported in the patch description.

### D5. A small link and path checker (agreed, 2026-12-19)

`scripts/check_docs.py` (standard library only, unit tested like
`check_compose_config.py`): every relative Markdown link resolves, and every
backticked path under `src/`, `tests/`, `scripts/` or `docs/` exists. It runs in
CI. Relative links in release notes already had to be rewritten as absolute links
(patches 0030 and 0031, with other follow-ups), and nine new pages multiply the
risk. It is wanted in CI, so it is built, with unit tests that fail before the
script exists and pass after.

### D6. Style

No em-dashes. Short sentences. Terms defined where first used, not in a
glossary only. Mermaid diagrams (GitHub renders them). Commands shown for both
PowerShell and a POSIX shell where they differ. No marketing words.

## 41.4 Order of work (agreed, 2026-12-19)

1. Phase 35 is built and validated first, because `05-question-planning.md`
   describes it.
2. Then the guide pages, one patch each, `00` first (everything links to it),
   with `05` last.
3. Then the README, `design.md` and `CONTRIBUTING.md` rewrites, so they link to
   pages that exist.
4. D5's checker lands before the pages so each page is checked as it arrives.

Patch numbers are assigned when each patch is delivered.

Phase 36 is docs only, so it does not delay the v0.8.0 release of Phase 35;
its changes ship in the next release.

## 41.4a Implementation notes: the checker (patch 0109)

Measured first, on the existing docs: 14 references across 49 files did not
resolve. Three were links or paths quoted inside inline code (a README line
quoted in design doc 23), which is quoted text, so the checker now ignores a link
inside a code span. One was real, `docs/design.md` pointing at the
non-existent file `system-design-full.md`, fixed. The rest were worked examples
about other projects, an elided name (`27-...-design.md`, skipped automatically)
and `docs/guide/`, which this phase adds.

What it checks, and does not, is in the script's docstring. Three choices worth
recording:

- **An allowlist with required reasons, and stale entries are errors.**
  Suppressions rot; an entry that matches nothing fails the run, so the three
  `docs/guide/` entries must be deleted when the first guide page lands.
- **It also runs as a test** (`test_the_repositorys_docs_have_no_broken_links_or_paths`),
  not only as a lint-job step, so a docs mistake fails `pytest` locally, before
  anyone pushes.
- **Symbols are matched as whole words in the file**, not resolved through an
  import. That is enough to catch a renamed or removed function, which is the
  realistic failure, without parsing Python.

Not done: checking that `#fragment` anchors match a heading. Worth adding if
broken anchors turn out to be a real problem.

## 41.5 Exit criteria

- The full suite, `ruff` and `mypy` stay clean (no code changes except D5).
- `scripts/check_docs.py` passes on the whole `docs/` tree and the README.
- A reader check: someone at the target level follows the README quick start
  and `01-one-session-end-to-end.md` without help and can answer the "check
  yourself" questions. This is the real test, and it needs a person.

## 41.6 Not changed

- The 39 design documents, other than the reading note in their README.
- `plan.md` structure and `CHANGELOG.md` history.
- Any application behaviour.
