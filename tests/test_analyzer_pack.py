"""viva.analyzer.pack: one import point for tree-sitter-language-pack, so the
rest of the code runs on both the 1.x API (module-level get_parser, download,
downloaded_languages, cache_dir) and the 2.x API (a `Pack` object).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import viva.analyzer.pack as pack_module


class _FakeDownloadError(Exception):
    pass


def _v1_module(calls: list):
    return SimpleNamespace(
        DownloadError=_FakeDownloadError,
        get_parser=lambda name: calls.append(("get_parser", name)) or "parser-1x",
        get_language=lambda name: calls.append(("get_language", name)) or "language",
        download=lambda names: calls.append(("download", list(names))) or len(names),
        downloaded_languages=lambda: ["python", "java"],
        cache_dir=lambda: "/cache/v1/libs",
    )


class _FakePack:
    """Stands in for the 2.x `Pack` object."""

    created = 0

    def __init__(self, calls: list):
        self.calls = calls

    @classmethod
    def default(cls):
        cls.created += 1
        return cls(cls.calls_sink)

    def parser(self, name):
        self.calls.append(("parser", name))
        return "parser-2x"

    def download(self, names):
        self.calls.append(("pack.download", list(names)))
        return len(names)

    def downloaded_languages(self):
        return ["go"]

    def cache_dir(self):
        return "/cache/v2/libs"


def _v2_module(calls: list):
    _FakePack.created = 0
    _FakePack.calls_sink = calls
    # No get_parser, download, downloaded_languages or cache_dir at module
    # level: that is what 2.x removed.
    return SimpleNamespace(
        DownloadError=_FakeDownloadError,
        get_language=lambda name: calls.append(("get_language", name)) or "language",
        Pack=_FakePack,
    )


@pytest.fixture(autouse=True)
def _fresh_default_pack():
    pack_module._default_pack.cache_clear()
    yield
    pack_module._default_pack.cache_clear()


def test_1x_functions_delegate_to_the_module_level_api(monkeypatch):
    calls: list = []
    monkeypatch.setattr(pack_module, "_api", _v1_module(calls))

    assert pack_module.get_parser("java") == "parser-1x"
    assert pack_module.get_language("java") == "language"
    assert pack_module.download(["go", "java"]) == 2
    assert pack_module.downloaded_languages() == ["python", "java"]
    assert pack_module.cache_dir() == "/cache/v1/libs"
    assert calls == [("get_parser", "java"), ("get_language", "java"), ("download", ["go", "java"])]


def test_2x_functions_delegate_to_the_pack_object(monkeypatch):
    calls: list = []
    monkeypatch.setattr(pack_module, "_api", _v2_module(calls))

    assert pack_module.get_parser("java") == "parser-2x"
    assert pack_module.get_language("java") == "language"
    assert pack_module.download(["go", "java"]) == 2
    assert pack_module.downloaded_languages() == ["go"]
    assert pack_module.cache_dir() == "/cache/v2/libs"
    assert calls == [("parser", "java"), ("get_language", "java"), ("pack.download", ["go", "java"])]


def test_2x_builds_one_pack_for_the_whole_process(monkeypatch):
    monkeypatch.setattr(pack_module, "_api", _v2_module([]))

    pack_module.get_parser("a")
    pack_module.download(["a"])
    pack_module.downloaded_languages()
    pack_module.cache_dir()

    assert _FakePack.created == 1


def test_download_errors_are_the_packs_download_error(monkeypatch):
    # Resolved when the module is imported, from whichever pack is installed.
    import tree_sitter_language_pack as real

    assert pack_module.DOWNLOAD_ERRORS == (real.DownloadError,)


def test_a_pack_without_download_error_gives_an_empty_tuple():
    # `except ()` catches nothing, so the general handler still applies.
    assert pack_module._download_errors(SimpleNamespace()) == ()
    assert pack_module._download_errors(SimpleNamespace(DownloadError=_FakeDownloadError)) == (_FakeDownloadError,)


def test_the_real_installed_pack_can_parse():
    # Whichever generation is installed, the five names work end to end.
    parser = pack_module.get_parser("python")
    assert parser.parse(b"x = 1\n").root_node.type == "module"
    assert pack_module.get_language("python") is not None
    assert "python" in pack_module.downloaded_languages()
    assert "tree-sitter-language-pack" in pack_module.cache_dir()
