"""Tree-sitter grammar availability, checked once per analysis run
(docs/plan.md Phase 32, docs/system-design/37-phase-32-grammar-download-
failure-design.md).

`tree-sitter-language-pack` downloads each grammar from a GitHub release the
first time `get_parser()` needs it. Before this module, a failed download was
not remembered, so every file in that language tried it again: a real Docker
run lost about 6 minutes to 14 failed downloads of the same Java grammar.

`ensure_grammars()` makes one attempt for every language a run needs and
returns the ones that could not be obtained, so the caller can fall back to
line-window extraction for those files at once. The result is for one run
only: a long-lived `viva serve` process must not carry one transient failure
into every later session.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable

import tree_sitter_language_pack as _pack
from tree_sitter_language_pack import download, downloaded_languages, get_parser

logger = logging.getLogger(__name__)

# `DownloadError` is looked up by name because requirements.txt allows
# tree-sitter-language-pack from 0.7 and an older release may not export it.
# An empty tuple in an `except` clause catches nothing, which is the right
# behavior there: the general handler still applies.
DOWNLOAD_ERRORS: tuple[type[Exception], ...] = tuple(
    err for err in (getattr(_pack, "DownloadError", None),) if err is not None
)

_REASON_MAX_CHARS = 200


def _missing(languages: list[str]) -> list[str]:
    try:
        cached = set(downloaded_languages())
    except Exception:  # noqa: BLE001 - treat an unreadable cache as empty
        logger.debug("could not list the downloaded grammars", exc_info=True)
        cached = set()
    return [language for language in languages if language not in cached]


def _short_reason(exc: Exception) -> str:
    lines = str(exc).strip().splitlines()
    text = lines[0] if lines else type(exc).__name__
    return text if len(text) <= _REASON_MAX_CHARS else text[: _REASON_MAX_CHARS - 3] + "..."


def ensure_grammars(language_keys: Iterable[str]) -> frozenset[str]:
    """Make the grammars for `language_keys` available; return the ones that
    could not be.

    Grammars already in the local cache need no network. The rest are fetched
    with one `download()` call. If it fails, or returns but leaves a language
    out of the cache, each language still missing is
    probed with `get_parser()` (instant for a package version that ships its
    grammars, and it is how such a version is told apart from one that needs
    the network); after the first `DownloadError` the remaining languages are
    marked unavailable without another attempt. This assumes a package version
    either bundles all of its grammars or none.

    One WARNING is logged when anything is unavailable, with the first line
    of the error and no traceback (the traceback is logged at DEBUG).
    """
    wanted = sorted(set(language_keys))
    if not wanted:
        return frozenset()
    missing = _missing(wanted)
    if not missing:
        return frozenset()

    failure: Exception
    try:
        download(missing)
    except Exception as exc:  # noqa: BLE001 - any failure means "not available"
        failure = exc
    else:
        # A normal return is not proof: tree-sitter-language-pack 1.15.8
        # returns a count from download() with the network down and nothing
        # in the cache. Trust the cache, not the return value.
        still_missing = _missing(missing)
        if not still_missing:
            return frozenset()
        failure = RuntimeError(
            f"download finished but {', '.join(still_missing)} not in the grammar cache"
        )

    logger.debug("grammar download failed", exc_info=failure)
    unavailable: set[str] = set()
    network_down = False
    for language in _missing(missing):
        if network_down:
            unavailable.add(language)
            continue
        try:
            get_parser(language)
        except DOWNLOAD_ERRORS:
            unavailable.add(language)
            network_down = True
        except Exception:  # noqa: BLE001 - this language is unusable; try the next
            unavailable.add(language)

    if unavailable:
        logger.warning(
            "Tree-sitter grammar download failed (%s); files in %s will use "
            "line-window extraction for this run",
            _short_reason(failure),
            ", ".join(sorted(unavailable)),
        )
    return frozenset(unavailable)
