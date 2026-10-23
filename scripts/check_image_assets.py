"""Check that the built Docker image's installed package is complete.

Runs INSIDE the image (the CI job pipes it to `python -` via
`docker run -i`), with the repo's `src/` mounted read-only at the path
given as argv[1]. Phase 24 (docs/system-design/29-phase-24-docker-ci-job-
design.md).

The image installs the project with a plain `pip install .` (a real
wheel build), so this is the same bug class `release.yml` guards against
for the standalone wheel (§27.8): non-.py files that setuptools drops
unless they are in `package-data`.

Phase 32 adds a check that every supported tree-sitter grammar loads from the
image as it is. The CI step runs the script as the `viva` user with the
network disabled, so a grammar that was not baked in cannot be quietly
downloaded to make the check pass.
"""
from __future__ import annotations

import importlib.util
import shutil
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

STATIC_FILES = ("index.html", "style.css", "app.js", "voice-worklet.js", "favicon.svg")


def find_problems(installed: Path, source_queries: Path) -> list[str]:
    problems: list[str] = []
    if "site-packages" not in installed.parts and "dist-packages" not in installed.parts:
        problems.append(
            f"viva is imported from {installed}, not from site-packages "
            "(the image must run a real install, not the source tree)"
        )
    for name in STATIC_FILES:
        if not (installed / "web" / "static" / name).is_file():
            problems.append(f"missing viva/web/static/{name} in the installed package")
    # Checked against the source tree's own list, so a newly added
    # language's query file is covered without editing this script.
    for scm in sorted(source_queries.glob("*.scm")):
        if not (installed / "analyzer" / "queries" / scm.name).is_file():
            problems.append(f"missing viva/analyzer/queries/{scm.name} in the installed package")
    if not any(source_queries.glob("*.scm")):
        problems.append(f"found no .scm files in {source_queries}; the check would pass vacuously")
    return problems


def find_grammar_problems(
    language_keys: Sequence[str],
    get_parser: Callable[[str], object],
    cache_dir: str,
) -> list[str]:
    """Phase 32 (docs/system-design/37-phase-32-grammar-download-failure-
    design.md): every language viva supports must load from what is already in
    the image. The CI step runs this with the network off, so a grammar that
    was not baked in fails here instead of on a user's first run."""
    if not language_keys:
        return ["found no languages to check; the grammar check would pass vacuously"]
    problems: list[str] = []
    for language in language_keys:
        try:
            get_parser(language)
        except Exception as exc:  # noqa: BLE001 - any failure is a missing grammar
            first_line = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
            problems.append(
                f"no usable tree-sitter grammar for {language} in the image "
                f"(cache: {cache_dir}): {first_line}"
            )
    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python - <source-queries-dir>", file=sys.stderr)
        return 2
    spec = importlib.util.find_spec("viva")
    if spec is None or spec.origin is None:
        print("FAIL: viva is not importable in the image", file=sys.stderr)
        return 1
    problems = find_problems(Path(spec.origin).parent, Path(argv[1]))
    # Imported here, not at the top: the pure functions above need only the
    # standard library, so the unit tests can load this file without them.
    import tree_sitter_language_pack as pack
    from viva.analyzer.languages import supported_language_keys

    problems += find_grammar_problems(supported_language_keys(), pack.get_parser, pack.cache_dir())
    if shutil.which("git") is None:
        problems.append("git is not installed in the image (GitPython needs the binary)")
    for problem in problems:
        print(f"FAIL: {problem}", file=sys.stderr)
    if not problems:
        print("image assets: OK")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
