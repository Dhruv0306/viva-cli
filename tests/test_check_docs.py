"""Tests for scripts/check_docs.py (Phase 36, docs/system-design/41-phase-36-
docs-rewrite-design.md D5).

The checker is standard library only and `scripts/` is not a package, so it is
loaded by path (same as test_ci_scripts.py). The last tests run it on this
repository's own docs.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


cd = _load("check_docs")


def _refs(text: str):
    return [(r.line, r.kind, r.target, r.symbol) for r in cd.extract_references(text)]


# --- extract_references: links ---


def test_a_relative_link_is_extracted_with_its_line_number():
    assert _refs("intro\nsee [the plan](docs/plan.md) now\n") == [
        (2, "link", "docs/plan.md", None)
    ]


def test_an_image_and_a_reference_definition_are_links_too():
    text = "![shot](docs/screenshots/a.png)\n\n[ref]: docs/plan.md\n"

    assert _refs(text) == [
        (1, "link", "docs/screenshots/a.png", None),
        (3, "link", "docs/plan.md", None),
    ]


def test_urls_anchors_and_mail_links_are_not_checked():
    text = "[a](https://example.com) [b](#section) [c](mailto:x@y.z) [d](//cdn.example.com/x)\n"

    assert _refs(text) == []


def test_an_anchor_is_cut_off_the_target():
    assert _refs("[a](docs/plan.md#phase-37)\n") == [(1, "link", "docs/plan.md", None)]


def test_angle_brackets_and_percent_encoding_are_undone():
    assert _refs("[a](<docs/my plan.md>) [b](docs/my%20plan.md)\n") == [
        (1, "link", "docs/my plan.md", None),
        (1, "link", "docs/my plan.md", None),
    ]


def test_a_link_inside_a_code_span_is_quoted_text_not_a_link():
    # design doc 23 quotes a README line that contains a link.
    assert _refs("the README says `see [LICENSE](LICENSE).` here\n") == []


def test_a_fenced_code_block_is_skipped():
    text = "```markdown\n[a](missing.md) `src/nope.py`\n```\n[b](docs/plan.md)\n"

    assert _refs(text) == [(4, "link", "docs/plan.md", None)]


def test_a_tilde_fence_is_skipped_too():
    assert _refs("~~~\n[a](missing.md)\n~~~\n") == []


# --- extract_references: backticked paths ---


def test_a_backticked_repo_path_is_extracted():
    assert _refs("edit `src/viva/config.py` first\n") == [
        (1, "path", "src/viva/config.py", None)
    ]


def test_a_symbol_suffix_is_split_off():
    assert _refs("`src/viva/planning.py::compute_replenished_plan`\n") == [
        (1, "path", "src/viva/planning.py", "compute_replenished_plan")
    ]


@pytest.mark.parametrize("span", ["src/viva/cli.py:120", "src/viva/cli.py:120-140"])
def test_a_line_number_suffix_is_dropped(span):
    assert _refs(f"`{span}`\n") == [(1, "path", "src/viva/cli.py", None)]


@pytest.mark.parametrize(
    "span",
    [
        "src/viva/*.py",          # a glob
        "src/<package>/x.py",     # a placeholder
        "docs/system-design/27-...-design.md",  # an elision
        "src/viva/a.py and b",    # prose
        "viva/config.py",         # no known top-level directory
        "config.py",
        "pytest tests/",          # a command, not a path
        "https://example.com/src/x.py",
    ],
)
def test_things_that_are_not_checkable_paths_are_skipped(span):
    assert _refs(f"`{span}`\n") == []


def test_a_directory_path_keeps_its_trailing_slash():
    assert _refs("see `docs/system-design/`\n") == [(1, "path", "docs/system-design/", None)]


# --- problem_with ---


def _tree(tmp_path: Path) -> Path:
    (tmp_path / "docs" / "guide").mkdir(parents=True)
    (tmp_path / "src" / "viva").mkdir(parents=True)
    (tmp_path / "docs" / "plan.md").write_text("# Plan\n")
    (tmp_path / "docs" / "guide" / "one.md").write_text("[up](../plan.md)\n")
    (tmp_path / "src" / "viva" / "config.py").write_text(
        "class Config:\n    def load(self):\n        pass\n\n\ndef helper():\n    pass\n"
    )
    (tmp_path / "README.md").write_text("[plan](docs/plan.md)\n")
    return tmp_path


def _ref(kind: str, target: str, symbol: str | None = None):
    return cd.Reference(line=1, kind=kind, target=target, symbol=symbol)


def test_a_link_resolves_relative_to_the_file_that_holds_it(tmp_path):
    root = _tree(tmp_path)
    source = root / "docs" / "guide" / "one.md"

    assert cd.problem_with(_ref("link", "../plan.md"), source, root) is None
    assert "does not exist" in cd.problem_with(_ref("link", "plan.md"), source, root)


def test_a_link_to_a_directory_is_fine_if_it_exists(tmp_path):
    root = _tree(tmp_path)

    assert cd.problem_with(_ref("link", "docs/guide"), root / "README.md", root) is None


def test_a_link_starting_with_a_slash_is_relative_to_the_repository_root(tmp_path):
    root = _tree(tmp_path)
    source = root / "docs" / "guide" / "one.md"

    assert cd.problem_with(_ref("link", "/docs/plan.md"), source, root) is None


def test_a_path_is_checked_against_the_repository_root_not_the_file(tmp_path):
    root = _tree(tmp_path)
    source = root / "docs" / "guide" / "one.md"

    assert cd.problem_with(_ref("path", "src/viva/config.py"), source, root) is None
    assert "does not exist" in cd.problem_with(_ref("path", "src/viva/gone.py"), source, root)


def test_a_trailing_slash_means_a_directory(tmp_path):
    root = _tree(tmp_path)

    assert cd.problem_with(_ref("path", "docs/guide/"), root / "README.md", root) is None
    assert "not a directory" in cd.problem_with(
        _ref("path", "docs/plan.md/"), root / "README.md", root
    )


@pytest.mark.parametrize("symbol", ["Config", "load", "helper", "Config.load"])
def test_a_symbol_that_appears_in_the_file_is_accepted(tmp_path, symbol):
    root = _tree(tmp_path)

    assert cd.problem_with(_ref("path", "src/viva/config.py", symbol), root / "README.md", root) is None


def test_a_symbol_missing_from_the_file_is_reported(tmp_path):
    root = _tree(tmp_path)

    problem = cd.problem_with(_ref("path", "src/viva/config.py", "Gone"), root / "README.md", root)

    assert problem is not None and "Gone" in problem


def test_a_symbol_is_matched_as_a_whole_word(tmp_path):
    root = _tree(tmp_path)

    # "help" appears inside "helper" but is not a symbol there.
    assert cd.problem_with(_ref("path", "src/viva/config.py", "help"), root / "README.md", root)


# --- allowlist ---


def test_an_allowlist_line_has_three_parts_and_comments_are_ignored():
    entries = cd.parse_allowlist(
        "# why this file exists\n\n"
        "docs/a.md :: src/x/y.py :: example from another project\n"
    )

    assert entries == [cd.AllowEntry("docs/a.md", "src/x/y.py", "example from another project")]


@pytest.mark.parametrize(
    "line",
    ["docs/a.md :: src/x.py", "docs/a.md :: :: reason", "docs/a.md :: src/x.py :: "],
)
def test_a_malformed_allowlist_line_is_an_error(line):
    with pytest.raises(ValueError, match="allowlist"):
        cd.parse_allowlist(line + "\n")


def test_a_reason_is_required_so_every_exception_is_explained():
    with pytest.raises(ValueError):
        cd.parse_allowlist("docs/a.md :: src/x.py :: \n")


# --- check ---


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_check_reports_each_problem_with_file_line_and_reference(tmp_path):
    root = _tree(tmp_path)
    _write(root, "docs/notes.md", "ok [a](plan.md)\nbad [b](missing.md) and `src/viva/gone.py`\n")

    findings = cd.check(root, [root / "docs" / "notes.md"], [])

    assert [(f.file, f.line) for f in findings] == [("docs/notes.md", 2), ("docs/notes.md", 2)]
    assert "missing.md" in findings[0].message and "src/viva/gone.py" in findings[1].message


def test_check_is_clean_when_everything_resolves(tmp_path):
    root = _tree(tmp_path)

    assert cd.check(root, [root / "README.md", root / "docs" / "guide" / "one.md"], []) == []


def test_an_allowlisted_reference_is_not_reported(tmp_path):
    root = _tree(tmp_path)
    _write(root, "docs/notes.md", "an example: `src/payments/handler.py`\n")
    allow = [cd.AllowEntry("docs/notes.md", "src/payments/handler.py", "illustrative")]

    assert cd.check(root, [root / "docs" / "notes.md"], allow) == []


def test_an_allowlist_entry_applies_only_to_its_own_file(tmp_path):
    root = _tree(tmp_path)
    _write(root, "docs/notes.md", "`src/payments/handler.py`\n")
    _write(root, "docs/other.md", "`src/payments/handler.py`\n")
    allow = [cd.AllowEntry("docs/notes.md", "src/payments/handler.py", "illustrative")]

    findings = cd.check(root, [root / "docs" / "notes.md", root / "docs" / "other.md"], allow)

    assert [f.file for f in findings] == ["docs/other.md"]


def test_an_allowlist_entry_that_matches_nothing_is_itself_reported(tmp_path):
    root = _tree(tmp_path)
    _write(root, "docs/notes.md", "all good [a](plan.md)\n")
    allow = [cd.AllowEntry("docs/notes.md", "src/payments/handler.py", "illustrative")]

    findings = cd.check(root, [root / "docs" / "notes.md"], allow)

    assert len(findings) == 1
    assert "stale allowlist entry" in findings[0].message


def test_an_allowlist_entry_for_a_file_not_being_checked_is_not_stale(tmp_path):
    root = _tree(tmp_path)
    allow = [cd.AllowEntry("docs/elsewhere.md", "src/x.py", "illustrative")]

    assert cd.check(root, [root / "README.md"], allow) == []


# --- default_files / main ---


def test_default_files_are_the_top_level_docs_and_everything_under_docs(tmp_path):
    root = _tree(tmp_path)
    _write(root, "CONTRIBUTING.md", "x\n")
    _write(root, "docs/system-design/01-a.md", "x\n")
    _write(root, "docs/screenshots/a.png", "not markdown")

    names = [p.relative_to(root).as_posix() for p in cd.default_files(root)]

    assert names == [
        "README.md", "CONTRIBUTING.md",
        "docs/guide/one.md", "docs/plan.md", "docs/system-design/01-a.md",
    ]


def test_main_exits_zero_and_says_so_when_clean(tmp_path, capsys):
    root = _tree(tmp_path)

    assert cd.main(["--root", str(root), "--allowlist", str(root / "none.txt")]) == 0
    assert "ok" in capsys.readouterr().out.lower()


def test_main_exits_one_and_lists_findings(tmp_path, capsys):
    root = _tree(tmp_path)
    _write(root, "docs/notes.md", "[b](missing.md)\n")

    code = cd.main(["--root", str(root), "--allowlist", str(root / "none.txt")])

    out = capsys.readouterr().out
    assert code == 1
    assert "docs/notes.md:1:" in out and "missing.md" in out


def test_main_exits_two_for_a_malformed_allowlist(tmp_path, capsys):
    root = _tree(tmp_path)
    bad = _write(root, "allow.txt", "docs/a.md :: src/x.py\n")

    assert cd.main(["--root", str(root), "--allowlist", str(bad)]) == 2


# --- this repository's own docs ---


def test_the_repositorys_docs_have_no_broken_links_or_paths():
    # The real check, in the ordinary suite, so a docs mistake fails
    # locally and in every CI job, not only in the lint job's own step.
    allow_file = ROOT / "docs" / "check_docs_allowlist.txt"
    allow = cd.parse_allowlist(allow_file.read_text(encoding="utf-8")) if allow_file.exists() else []

    findings = cd.check(ROOT, cd.default_files(ROOT), allow)

    assert findings == [], "\n".join(f"{f.file}:{f.line}: {f.message}" for f in findings)
