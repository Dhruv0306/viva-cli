"""FR12: build a question/coverage plan from the Project Profile.

Distribution strategy (docs/system-design/10-phase-5-questiongen-design.md
§10.2): one slot is guaranteed per category first (covering the fixed
5-category set FR12 requires), then remaining slots up to
`config.max_questions` are distributed round-robin across categories,
preferring modules with the highest `file_count` -- bigger modules get
proportionally more coverage without any module going fully unasked-about
as long as slots remain. Once every source module already has a
module-level item and slots still remain (a repo with few top-level
directories, e.g. a single-package layout), Pass 3 drops to file-level
targeting within those same modules rather than leaving slots unused --
see §10.8 below.

`architecture` is deliberately never paired with a specific module -- it
grounds against project-level context (entry points / architecture
summary), not one module's chunks (see `retrieval.py`).

**Source vs. non-source modules** (bug found via real-repo testing against
pallets/click, see docs/system-design/10-phase-5-questiongen-design.md
§10.7): `ProjectProfile.modules[].module` is literally the top-level
directory name (`ingest/sampling.py::_top_level_module`) -- `tests` and
`docs` are exactly as much a "module" as the real source package is. A
naive "biggest module by file_count" pick is wrong for
`implementation_detail`/`tech_choice_rationale`/`error_handling`: on
click, `tests/` and `docs/` both have more files than the `click/`
package itself, so every one of those categories got planned against
`tests` or `docs`, and the `where={"module": ...}` retrieval filter then
locked grounding to that directory before the test-path post-filter in
`retrieval.py` ever got a chance to help.

`_is_source_module()` excludes known non-source top-level directory names
from the pool those three categories pick from -- both a hardcoded
denylist vocabulary (tests/docs/examples/scripts/vendor/build/...) and a
general dot-prefix rule (`.github`, `.circleci`, etc., found via a second
instance of this same bug on the same real click run -- see
docs/system-design/10-phase-5-questiongen-design.md §10.7). `testing_strategy` is the
mirror image: it deliberately targets a test-like directory when one
exists (`_find_test_module()`), rather than being distributed across
source modules in Pass 2 the way the other three are -- pairing
`testing_strategy` with e.g. `target_module="click"` would filter
retrieval to a directory that (for a click-shaped repo, where tests live
under a separate top-level `tests/`) contains no test chunks at all.

**File-level fallback** (§10.8): click's real module list is only
`src`/`tests` once non-source directories are excluded -- Pass 2 has
nowhere left to distribute extra slots to, so a repo shaped like this
only ever produced 5 of `MAX_QUESTIONS`'s default 8. Pass 3 fills the
remaining slots with `implementation_detail`/`tech_choice_rationale`/
`error_handling` items scoped to a *specific file* within a source
module (`QuestionPlanItem.target_file`) rather than leaving slots empty
once modules run out -- multiple, more specific questions about the same
module's richest files instead of one broad module-level question.
"""
from __future__ import annotations

import logging
from collections import Counter

from viva.config import Config
from viva.ingest.models import SampledFile
from viva.profile import ProjectProfile
from viva.questiongen.models import QuestionCategory, QuestionPlanItem
from viva.questiongen.retrieval import ARCHITECTURE_TOPICS

_CATEGORIES: tuple[QuestionCategory, ...] = (
    "architecture",
    "implementation_detail",
    "tech_choice_rationale",
    "error_handling",
    "testing_strategy",
)

# Categories distributed across *source* modules in Pass 2, then across
# specific files within those modules in Pass 3. Excludes
# "testing_strategy" (targets a dedicated test-like module instead, see
# module docstring) and "architecture" (never module-scoped).
_PER_MODULE_CATEGORIES: tuple[QuestionCategory, ...] = (
    "implementation_detail",
    "tech_choice_rationale",
    "error_handling",
)

# Mirrors ingest/sampling.py's _TEST_DIR_NAMES plus its
# _LOW_PRIORITY_DIR_NAMES vocabulary (docs/scripts/examples) -- not a
# direct import, since these are private to that module and belong to a
# different component (see retrieval.py's _is_test_path docstring for the
# same rationale). "" covers the loose-root-files bucket
# (`_top_level_module` returns "" for files directly under repo root).
_TEST_MODULE_NAMES = frozenset({"tests", "test", "__tests__", "spec", "specs"})
_NON_SOURCE_MODULE_NAMES = _TEST_MODULE_NAMES | frozenset(
    {"docs", "doc", "documentation", "examples", "example", "scripts", "script",
     "sample", "samples", "demo", "demos", "benchmark", "benchmarks", "",
     # Common vendored/build/dependency directories -- not tooling-config
     # (those are covered by the dot-prefix rule in _is_source_module),
     # but just as clearly never a repo's own implementation.
     "node_modules", "vendor", "dist", "build", "target"}
)


def _is_source_module(module_name: str) -> bool:
    if module_name.startswith("."):
        # Dot-prefixed top-level directories are universally tooling/CI
        # config, never source -- found via the same real-repo click run
        # (a second instance of this bug class): a hardcoded denylist
        # will always miss the next repo's specific tooling directory
        # name, but "starts with a dot" generalizes across essentially
        # every repo (.github, .circleci, .vscode, .git, ...) instead of
        # playing whack-a-mole with one entry per ecosystem.
        return False
    return module_name.lower() not in _NON_SOURCE_MODULE_NAMES


def _ranked_files_by_module(sampled_files: list[SampledFile]) -> dict[str, list[str]]:
    """Rank each module's non-test files by likely importance, for
    Pass 3's file-level targeting: `always_include` files (README/entry
    point/manifest -- Ingest already flagged these as notable) first,
    then largest-by-size_bytes as a coarse proxy for "substantial
    implementation" (no richer per-file signal survives to the Project
    Profile -- import-graph centrality is ephemeral to Phase 2's sampling
    ranking, never persisted onto `SampledFile`). Test files are excluded
    -- Pass 3 only serves the per-module categories, none of which are
    `testing_strategy`.
    """
    by_module: dict[str, list[SampledFile]] = {}
    for f in sampled_files:
        if f.is_test:
            continue
        by_module.setdefault(f.module, []).append(f)

    ranked: dict[str, list[str]] = {}
    for module, files in by_module.items():
        files.sort(key=lambda f: (not f.always_include, -f.size_bytes))
        ranked[module] = [f.path for f in files]
    return ranked


logger = logging.getLogger(__name__)

# Phase 35 (docs/system-design/40-phase-35-bounded-question-plan-design.md
# D3): the architecture quota scales with how much source there is. These
# are not calibrated against real data yet -- the Phase 35 real runs are the
# check -- and are module constants, not Config fields, on purpose (D4).
#
# One source file has no room for security/integration/concurrency angles;
# those topics are still skipped at ask time when nothing grounds them, but
# planning them for a file the size of a tweet only burns slots.
_SINGLE_FILE_TOPICS = ("overview", "pipeline")
# Pass 1.5's second round per topic needs enough files for a topic to have a
# second angle.
_EXTRA_ARCH_ROUND_MIN_FILES = 4


def single_file_modules(profile: ProjectProfile) -> frozenset[str]:
    """Modules with exactly one non-test sampled file.

    In such a module a file-level item and a module-level item target the
    same code (docs/system-design/31-phase-26-followups-design.md §31.2).
    """
    counts = Counter(f.module for f in profile.sampled_files if not f.is_test)
    return frozenset(module for module, count in counts.items() if count == 1)


def question_identity(
    category: str,
    target_module: str | None,
    target_file: str | None,
    architecture_topic: str | None,
    single_file_modules: frozenset[str],
) -> tuple[str | None, ...]:
    """What "the same question" means (docs/system-design/31-phase-26-
    followups-design.md §31.2).

    Architecture questions are the same when the topic is. Per-module
    questions are the same when category and target are. In a module with
    exactly one source file, a file-level item and a module-level item
    target the same code, so they share an identity; in a module with
    several files they do not, because a file-level question really does
    ask about something narrower.
    """
    if category == "architecture":
        return (category, architecture_topic)
    if target_file and target_module in single_file_modules:
        return (category, target_module, None)
    return (category, target_module, target_file)


def build_coverage_plan(profile: ProjectProfile, config: Config) -> list[QuestionPlanItem]:
    """Build the initial (non-followup) coverage plan (FR12).

    Bounded by `config.max_questions`. Returns fewer than
    `max_questions` items only if the profile has too few source modules
    *and files within them* (and, since Phase 13, architecture topics)
    to fill every slot -- never pads with duplicate (category, module,
    file[, architecture_topic]) combinations to hit the count. Since
    Phase 35 a file-level item that targets the same code as a planned
    module-level item counts as a duplicate (`question_identity`), and no
    `testing_strategy` item is planned for a profile with no test files.
    Also since Phase 35, the architecture quota scales with the number of
    non-test source files the profile lists: one file plans only the
    `overview` and `pipeline` topics, and the extra round (Pass 1.5) needs
    at least `_EXTRA_ARCH_ROUND_MIN_FILES` files. A profile that lists no
    sampled files keeps the full quota.

    Pass order (docs/system-design/18-phase-13-architecture-tier-
    questions-design.md §18.2): one slot per architecture topic, then one
    slot per each remaining category (Pass 1) -- one extra slot per
    architecture topic (Pass 1.5) -- per-module round-robin for the other
    three categories (Pass 2) -- file-level fallback within those modules
    (Pass 3). Ask *order* within a live session is a separate concern
    handled by `orchestrator.py`'s phase-keyed ranking, not by this
    function's return order.
    """
    max_questions = config.max_questions
    modules_by_size = sorted(profile.modules, key=lambda m: m.file_count, reverse=True)
    all_module_names = [m.module for m in modules_by_size]

    source_module_names = [n for n in all_module_names if _is_source_module(n)]
    # A repo that's genuinely all-docs/all-tests at the top level (no
    # identifiable source directory) shouldn't leave implementation-ish
    # categories with nothing to target -- fall back to the unfiltered
    # list rather than producing an empty plan for those categories.
    if not source_module_names:
        source_module_names = all_module_names

    test_module = next((n for n in all_module_names if n.lower() in _TEST_MODULE_NAMES), None)
    # No dedicated tests/ directory (e.g. co-located *_test.go files) --
    # fall back to the same largest-source-module target the other
    # categories use, relying on retrieval.py's test-path preference to
    # surface the co-located test chunks within it.
    testing_target = test_module if test_module is not None else (
        source_module_names[0] if source_module_names else None
    )

    # Phase 35 D3: count the non-test source files the profile lists. Only
    # files in source modules count (docs/scripts are not what the
    # architecture questions are about); an all-docs repo counts every
    # non-test file, mirroring the source_module_names fallback above. With
    # no sampled files at all there is nothing to scale by, so the quota
    # stays what it was before Phase 35.
    non_test_files = [f for f in profile.sampled_files if not f.is_test]
    source_files = [f for f in non_test_files if _is_source_module(f.module)] or non_test_files
    sized_by_content = bool(profile.sampled_files)
    if sized_by_content and len(source_files) == 1:
        topics = [t for t in ARCHITECTURE_TOPICS if t in _SINGLE_FILE_TOPICS]
    else:
        topics = list(ARCHITECTURE_TOPICS)
    extra_round = (not sized_by_content) or len(source_files) >= _EXTRA_ARCH_ROUND_MIN_FILES

    items: list[QuestionPlanItem] = []
    seen: set[tuple[str | int | None, ...]] = set()
    single_modules = single_file_modules(profile)

    def _add(
        category: QuestionCategory,
        target_module: str | None,
        target_file: str | None = None,
        architecture_topic: str | None = None,
    ) -> bool:
        key: tuple[str | int | None, ...]
        if category == "architecture":
            # Phase 13 (docs/system-design/18-phase-13-architecture-tier-
            # questions-design.md §18.2): multiple questions per topic are
            # allowed and expected -- target_module/target_file are always
            # None for every architecture item, so a plain identity would
            # treat every one of them as a duplicate and silently drop all
            # but the first. Key on an occurrence count instead, so each
            # new instance of the same topic gets a fresh key.
            occurrence = sum(
                1 for item in items
                if item.category == "architecture" and item.architecture_topic == architecture_topic
            )
            key = (category, architecture_topic, occurrence)
        else:
            # Phase 35 (docs/system-design/40-phase-35-bounded-question-
            # plan-design.md D1): the same rule replenishment uses, so a
            # file-level item in a one-file module is not planned beside
            # the module-level item that targets the same code.
            key = question_identity(
                category, target_module, target_file, architecture_topic, single_modules
            )
        if key in seen:
            return False
        seen.add(key)
        items.append(
            QuestionPlanItem(
                id=f"q_{len(items) + 1:02d}",
                category=category,
                target_module=target_module,
                target_file=target_file,
                architecture_topic=architecture_topic,
            )
        )
        return True

    # Pass 1: guarantee one slot per architecture topic (Phase 13 --
    # replaces the single architecture slot the original FR12 category
    # set got), then one slot per each of the remaining four categories.
    for topic in topics:
        if len(items) >= max_questions:
            break
        _add("architecture", None, architecture_topic=topic)

    for category in _CATEGORIES:
        if category == "architecture":
            continue
        if len(items) >= max_questions:
            break
        if category == "testing_strategy":
            # Phase 35 (docs/system-design/40-phase-35-bounded-question-
            # plan-design.md D2): the Analyzer sets this flag when it saw
            # at least one test file. Without one there is nothing to ask
            # about, and the source-module fallback above would plan a
            # question the code cannot support.
            if not profile.test_coverage_present:
                continue
            target_module = testing_target
        else:
            target_module = source_module_names[0] if source_module_names else None
        _add(category, target_module)

    # Pass 1.5 (Phase 13, docs/system-design/18-phase-13-architecture-
    # tier-questions-design.md §18.2): give each architecture topic one
    # *extra* question before Pass 2 starts spending budget on per-module
    # categories -- extra architecture depth is preferred over extra
    # per-module depth when budget is tight. Deliberately capped at one
    # extra round rather than an unbounded round-robin (a topic has no
    # natural exhaustion the way a (category, module) pair does, so an
    # uncapped loop here would consume 100% of any remaining budget and
    # starve Pass 2/3 entirely). Revisit as a config knob (e.g.
    # ARCHITECTURE_EXTRA_ROUNDS) if one extra question per topic isn't
    # enough depth in practice.
    for topic in topics if extra_round else ():
        if len(items) >= max_questions:
            break
        _add("architecture", None, architecture_topic=topic)

    # Pass 2: distribute remaining slots round-robin across the
    # per-module categories x source modules, biggest modules first,
    # until max_questions is hit or every (category, module) combination
    # has been used.
    module_idx = 1  # source_module_names[0] was already used in Pass 1 above
    exhausted = False
    while len(items) < max_questions and not exhausted:
        exhausted = True
        for category in _PER_MODULE_CATEGORIES:
            if len(items) >= max_questions:
                break
            if module_idx >= len(source_module_names):
                continue
            if _add(category, source_module_names[module_idx]):
                exhausted = False
        module_idx += 1

    # Pass 3: once every source module already has a module-level item
    # and slots still remain (e.g. click: only src/tests survive
    # filtering, so Pass 2 never runs), drop to file-level targeting --
    # multiple, more specific per-module-category questions about a
    # module's richest files instead of leaving slots unused.
    if len(items) < max_questions and source_module_names:
        files_by_module = _ranked_files_by_module(profile.sampled_files)
        rank = 0
        exhausted = False
        while len(items) < max_questions and not exhausted:
            exhausted = True
            for module in source_module_names:
                files = files_by_module.get(module, [])
                if rank >= len(files):
                    continue
                target_file = files[rank]
                for category in _PER_MODULE_CATEGORIES:
                    if len(items) >= max_questions:
                        break
                    if _add(category, module, target_file):
                        exhausted = False
                if len(items) >= max_questions:
                    break
            rank += 1

    logger.info(
        "Question plan sized by content: source_files=%s tests=%s "
        "architecture_topics=%d extra_round=%s items=%d",
        len(source_files) if sized_by_content else "unknown",
        profile.test_coverage_present, len(topics), extra_round, len(items),
    )
    return items
