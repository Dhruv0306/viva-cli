"""One import point for tree-sitter-language-pack (docs/plan.md Phase 33,
docs/system-design/38-phase-33-grammar-pack-2x-compatibility-design.md).

The pack changed its API between major versions:

- 1.x exports module-level functions: `get_parser`, `get_language`,
  `download`, `downloaded_languages` and `cache_dir`.
- 2.x removed all of those except `get_language`. The same operations are
  methods on a `Pack` object (`Pack.default()`): `parser`, `download`,
  `downloaded_languages` and `cache_dir`.

The rest of viva imports the five names below from here and does not care
which generation is installed. The errors keep their names in both
(`DownloadError`), and `download()` and the parser lookups raise it the same
way when the network is down.
"""
from __future__ import annotations

import functools
from typing import Any, cast

import tree_sitter_language_pack as _pack
from tree_sitter import Language, Parser


def _download_errors(module: Any) -> tuple[type[Exception], ...]:
    # Looked up by name because requirements allow tree-sitter-language-pack
    # from 0.7 and an older release may not export `DownloadError`. An empty
    # tuple in an `except` clause catches nothing, which is the right
    # behavior there: the caller's general handler still applies.
    error = getattr(module, "DownloadError", None)
    return (error,) if error is not None else ()


# The module typed as Any: its stubs differ between 1.x and 2.x, so naming a
# function that exists in only one of them would need a per-version ignore.
_api: Any = _pack

DOWNLOAD_ERRORS: tuple[type[Exception], ...] = _download_errors(_pack)


def _is_2x() -> bool:
    # 2.x is the generation without the module-level get_parser.
    return not hasattr(_api, "get_parser")


@functools.lru_cache(maxsize=1)
def _default_pack() -> Any:
    """The 2.x `Pack`, built once per process."""
    return _api.Pack.default()


def get_parser(name: str) -> Parser:
    if _is_2x():
        return cast(Parser, _default_pack().parser(name))
    return cast(Parser, _api.get_parser(name))


def get_language(name: str) -> Language:
    return cast(Language, _api.get_language(name))


def download(names: list[str]) -> int:
    if _is_2x():
        return cast(int, _default_pack().download(names))
    return cast(int, _api.download(names))


def downloaded_languages() -> list[str]:
    if _is_2x():
        return list(_default_pack().downloaded_languages())
    return list(_api.downloaded_languages())


def cache_dir() -> str:
    if _is_2x():
        return str(_default_pack().cache_dir())
    return str(_api.cache_dir())
