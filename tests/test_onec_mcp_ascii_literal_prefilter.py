from __future__ import annotations

from pathlib import Path

import pytest

from integrations.onec_mcp import indexed_transport as indexed_transport_module


@pytest.mark.parametrize(
    ("query", "text"),
    (
        ("Disk", "// Diſk\n"),
        ("Kilo", "// KILO\n"),
        ("Index", "// İndex\n"),
    ),
)
def test_ascii_prefilter_preserves_python_ignorecase_special_folds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    text: str,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "Module.bsl").write_text(text, encoding="utf-8")
    index = indexed_transport_module._FastInitialSourceSearchIndex(
        source,
        tmp_path / "cache",
        "h" * 64,
    )
    monkeypatch.setattr(indexed_transport_module, "_COLD_LIVE_SCAN_FILE_THRESHOLD", 1)

    result = index.search(query, max_results=50, case_insensitive=True)

    assert [(match.path.value, match.line) for match in result.matches] == [
        ("Module.bsl", 1)
    ]
    assert not result.refresh.performed


def test_ascii_prefilter_skips_unicode_decode_for_non_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "Module.bsl").write_text("// Nothing here\n", encoding="utf-8")
    index = indexed_transport_module._FastInitialSourceSearchIndex(
        source,
        tmp_path / "cache",
        "i" * 64,
    )
    monkeypatch.setattr(indexed_transport_module, "_COLD_LIVE_SCAN_FILE_THRESHOLD", 1)

    def unexpected_read_text(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("ASCII noncandidate must not be Unicode-decoded")

    monkeypatch.setattr(Path, "read_text", unexpected_read_text)

    result = index.search("MissingNeedle", max_results=50, case_insensitive=True)

    assert result.matches == ()
    assert not result.refresh.performed
