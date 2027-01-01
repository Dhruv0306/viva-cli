"""Check that the docs point at things that exist.

Phase 36 (docs/system-design/41-phase-36-docs-rewrite-design.md D4 and D5).
Standard library only. From the repository root:

    python scripts/check_docs.py
    python scripts/check_docs.py --root . --allowlist docs/check_docs_allowlist.txt

It reads README.md, CONTRIBUTING.md, CHANGELOG.md and every Markdown file under
docs/, and reports, as `file:line: message`:

- a relative Markdown link (`[text](target)`, an image, or a `[ref]: target`
  definition) whose target does not exist, resolved from the file that holds it
  (a leading `/` means the repository root; `#fragment` and `?query` are cut
  off, and the fragment itself is not checked);
- a backticked path that starts with `src/`, `tests/`, `scripts/` or `docs/` and
  does not exist (a trailing `/` means it must be a directory);
- `path::Symbol`, when the file exists but the symbol's first dotted part does
  not appear in it as a whole word, so `src/viva/config.py::Config.load` needs
  the word `Config` in that file.

Not checked, on purpose: URLs and bare anchors; anything in a fenced code
block; a link inside an inline code span (that is quoted text); a backticked
span with a glob (`*`), a placeholder (`<x>`), an elision (`...`), spaces or
no known top-level directory.

Exceptions live in an allowlist, one per line, `file :: reference :: reason`,
with `#` comments. The reason is required, and an entry that matches nothing is
itself reported, so the list cannot fill up with stale suppressions.

Exit status: 0 clean, 1 findings, 2 a malformed allowlist.
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

CHECKED_PREFIXES = ("src/", "tests/", "scripts/", "docs/")
TOP_LEVEL_DOCS = ("README.md", "CONTRIBUTING.md", "CHANGELOG.md")

_INLINE_LINK = re.compile(r"!?\[[^\]]*\]\(\s*(<[^>]*>|[^)\s]+)(?:\s+\"[^\"]*\")?\s*\)")
_REFERENCE_DEFINITION = re.compile(r"^ {0,3}\[[^\]]+\]:\s*(<[^>]*>|\S+)")
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")
_PATH_CHARS = re.compile(r"^[\w./\-]+$")
_LINE_SUFFIX = re.compile(r":\d+(?:-\d+)?$")
_UNCHECKABLE = re.compile(r"[*<>{}\[\]|\s]|\.\.\.")


@dataclass(frozen=True)
class Reference:
    line: int
    kind: str  # "link" or "path"
    target: str
    symbol: str | None = None


@dataclass(frozen=True)
class AllowEntry:
    file: str
    reference: str
    reason: str


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    message: str


def _prose_lines(text: str) -> list[tuple[int, str]]:
    """(line number, line) for every line outside a fenced code block."""
    lines: list[tuple[int, str]] = []
    fence: str | None = None
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip()
        marker = stripped[:3]
        if marker in ("```", "~~~"):
            if fence is None:
                fence = marker
            elif marker == fence:
                fence = None
            continue
        if fence is None:
            lines.append((number, line))
    return lines


def _link_target(raw: str) -> str | None:
    target = raw.strip()
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1]
    if not target or target.startswith("#") or target.startswith("//") or _SCHEME.match(target):
        return None
    target = re.split(r"[#?]", target, maxsplit=1)[0]
    return unquote(target) or None


def _path_from_span(span: str) -> tuple[str, str | None] | None:
    if not span.startswith(CHECKED_PREFIXES) or _UNCHECKABLE.search(span):
        return None
    symbol = None
    if "::" in span:
        span, symbol = span.split("::", 1)
    span = _LINE_SUFFIX.sub("", span)
    if not _PATH_CHARS.match(span):
        return None
    return span, symbol or None


def extract_references(text: str) -> list[Reference]:
    references: list[Reference] = []
    for number, line in _prose_lines(text):
        without_code = _CODE_SPAN.sub("", line)
        raw_targets = _INLINE_LINK.findall(without_code)
        definition = _REFERENCE_DEFINITION.match(without_code)
        if definition:
            raw_targets.append(definition.group(1))
        for raw in raw_targets:
            target = _link_target(raw)
            if target is not None:
                references.append(Reference(number, "link", target))
        for span in _CODE_SPAN.findall(line):
            parsed = _path_from_span(span)
            if parsed is not None:
                references.append(Reference(number, "path", parsed[0], parsed[1]))
    return references


def problem_with(reference: Reference, source: Path, root: Path) -> str | None:
    """Why `reference` (found in `source`) is wrong, or None if it is fine."""
    target = reference.target
    if reference.kind == "link":
        base = root if target.startswith("/") else source.parent
        resolved = base / target.lstrip("/")
        if not resolved.exists():
            return f"link target does not exist: {reference.target}"
        return None

    wants_directory = target.endswith("/")
    resolved = root / target.rstrip("/")
    if not resolved.exists():
        return f"path does not exist: {reference.target}"
    if wants_directory and not resolved.is_dir():
        return f"path is not a directory: {reference.target}"
    if reference.symbol and resolved.is_file():
        name = reference.symbol.split(".", 1)[0]
        try:
            text = resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        if not re.search(rf"\b{re.escape(name)}\b", text):
            return f"symbol {name!r} not found in {reference.target}"
    return None


def parse_allowlist(text: str) -> list[AllowEntry]:
    entries: list[AllowEntry] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("::")]
        if len(parts) != 3 or not all(parts):
            raise ValueError(
                f"allowlist line {number}: expected `file :: reference :: reason`, got {raw!r}"
            )
        entries.append(AllowEntry(*parts))
    return entries


def _as_written(reference: Reference) -> str:
    """The reference the way an allowlist entry spells it."""
    if reference.symbol:
        return f"{reference.target}::{reference.symbol}"
    return reference.target


def check(root: Path, files: list[Path], allow: list[AllowEntry]) -> list[Finding]:
    findings: list[Finding] = []
    used: set[AllowEntry] = set()
    checked = {path.relative_to(root).as_posix() for path in files}
    for path in files:
        relative = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        for reference in extract_references(text):
            problem = problem_with(reference, path, root)
            if problem is None:
                continue
            match = next(
                (
                    entry
                    for entry in allow
                    if entry.file == relative
                    and entry.reference in (reference.target, _as_written(reference))
                ),
                None,
            )
            if match is not None:
                used.add(match)
                continue
            findings.append(Finding(relative, reference.line, problem))
    for entry in allow:
        if entry.file in checked and entry not in used:
            findings.append(
                Finding(entry.file, 0, f"stale allowlist entry: {entry.reference} ({entry.reason})")
            )
    return findings


def default_files(root: Path) -> list[Path]:
    files = [root / name for name in TOP_LEVEL_DOCS if (root / name).is_file()]
    docs = root / "docs"
    if docs.is_dir():
        files += sorted(docs.rglob("*.md"))
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=Path("."), help="repository root")
    parser.add_argument(
        "--allowlist", type=Path, default=None,
        help="default: <root>/docs/check_docs_allowlist.txt if it exists",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()

    allow_path = args.allowlist or (root / "docs" / "check_docs_allowlist.txt")
    try:
        allow = (
            parse_allowlist(allow_path.read_text(encoding="utf-8")) if allow_path.is_file() else []
        )
    except ValueError as exc:
        print(f"check_docs: {exc}")
        return 2

    files = default_files(root)
    findings = check(root, files, allow)
    for finding in findings:
        print(f"{finding.file}:{finding.line}: {finding.message}")
    if findings:
        print(f"\ncheck_docs: {len(findings)} problem(s) in {len(files)} file(s)")
        return 1
    print(f"check_docs: ok ({len(files)} files checked)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
