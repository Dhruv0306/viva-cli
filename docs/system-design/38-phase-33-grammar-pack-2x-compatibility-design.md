# System Design Reference -- Part 38: Phase 33 Grammar Pack 2.x Compatibility

> Part of the full system-design reference. See `README.md` in this folder
> for the complete set of parts. Implementation design for `docs/plan.md`
> Phase 33. Written against `main` with Phase 32 merged.

## 38.1 What happened

Dependabot PR #21 widens `tree-sitter-language-pack` from `>=0.7,<2.0` to
`>=0.7,<3.0`. It changes only `pyproject.toml` and `requirements.txt`, so CI
on that PR installs the newest release, 2.2.0, and the package fails at
import: 2.x no longer exports `get_parser`, `download`,
`downloaded_languages` or `cache_dir`. Every job that imports viva fails, and
the Docker bake step (`t.download`) would too.

The goal is to accept the Dependabot change as it is (no revert, no ignore
rule) and make the code work on both API generations.

## 38.2 The two APIs

Checked on 1.15.8, 1.22.1, 1.29.0 and 2.2.0.

| Operation | 1.x | 2.x |
|---|---|---|
| parser for a language | `get_parser(name)` | `Pack.default().parser(name)` |
| language object | `get_language(name)` | `get_language(name)` (unchanged) |
| fetch grammars | `download(names)` | `Pack.default().download(names)` |
| which are cached | `downloaded_languages()` | `Pack.default().downloaded_languages()` |
| cache directory | `cache_dir()` | `Pack.default().cache_dir()` |
| error | `DownloadError` | `DownloadError` (same name) |

Behavior that matters and was measured on 2.2.0: with no network,
`download()` raises `DownloadError` (1.15.8 returned a count and fetched
nothing; the Phase 32 preflight already checks the cache, so both are
handled); a parser lookup for an uncached language raises `DownloadError`; the
cache path is versioned (`.../tree-sitter-language-pack/v2.2.0/libs`); with
the `bundles` directory deleted, every grammar still loads offline.

## 38.3 Decisions

### 38.3.1 One import point: `viva.analyzer.pack`

A small module exposes `get_parser`, `get_language`, `download`,
`downloaded_languages`, `cache_dir` and `DOWNLOAD_ERRORS`, and picks the
implementation by whether the installed pack still has the module-level
`get_parser` (1.x) or not (2.x). Everything else imports from it:
`extract.py`, `grammars.py`, `scripts/check_image_assets.py` and the
Dockerfile bake line. The 2.x `Pack` is built once per process.

**Why a shim and not a migration to 2.x only.** `requirements.txt` still
allows 1.x, and the Docker image and CI resolve whatever is newest, so both
generations are live. One layer keeps the choice out of the call sites.

### 38.3.2 What does not change

- The Phase 32 preflight, fail-fast and note behavior (it only changes where
  it imports from; its tests patch the same names).
- The Dockerfile's bake-then-drop-`bundles` step and the CI offline check.
- The version bounds: this phase does not edit `pyproject.toml` or
  `requirements.txt`. Dependabot's PR carries the widened bound; once this
  phase is on `main`, `@dependabot rebase` re-runs its CI against it.
- No new `Config` field.

## 38.4 Tests and real-world validation

Unit tests (`tests/test_analyzer_pack.py`, written to fail before the code):
both generations through fake modules (delegation, one `Pack` per process, the
2.x shape having none of the removed module-level names), the error lookup with
and without `DownloadError`, and the real installed pack parsing end to end.
The whole suite was also run on each pack version below.

Not testable here: the PR #21 CI run itself, a Docker build on 2.x, and
native Windows on 2.x.

## 38.5 Implementation notes

Full suite (1043 passed, 1 skipped) on each of tree-sitter-language-pack
1.15.8, 1.22.1, 1.29.0 and 2.2.0, in separate virtual environments; `ruff` and
`mypy` clean. On 2.2.0 the following were also run by hand: the Phase 32
preflight with an empty cache and a dead network (one warning, both languages
unavailable, 0.0 s), the exact Dockerfile bake `python -c` line against a clean
`HOME` (exit 0, 25 MB with `bundles` removed), and the CI image check against
that cache with the network blocked (no problems).

The module-level alias to the pack (`_api`, typed `Any`) exists because the
stubs differ by generation: naming a function that exists in only one of them
would need a different `type: ignore` per version.

Still to confirm outside the authoring sandbox: PR #21's CI after
`@dependabot rebase`, a Docker build resolving 2.x, and native Windows on 2.x.

