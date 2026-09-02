from __future__ import annotations

from pathlib import Path

import pytest

from integrations.onec_mcp import indexed_transport as indexed_transport_module
from integrations.onec_mcp import native_prefilter_transport as native_prefilter_module


def test_native_ignorecase_prefilter_uses_fold_safe_segment() -> None:
    assert (
        native_prefilter_module._native_ascii_prefilter_literal(
            "BenchmarkLunaBroken",
            case_insensitive=True,
        )
        == "Benchmar"
    )
    assert (
        native_prefilter_module._native_ascii_prefilter_literal(
            "Disk",
            case_insensitive=True,
        )
        is None
    )


def test_streaming_partial_anchor_is_limited_to_high_specificity_symbols() -> None:
    assert native_prefilter_module._streaming_partial_anchor(
        "BenchmarkLunaBroken",
        case_insensitive=True,
    )
    assert not native_prefilter_module._streaming_partial_anchor(
        "OrdinaryIdentifier",
        case_insensitive=True,
    )
    assert not native_prefilter_module._streaming_partial_anchor(
        "BenchmarkLunaBroken",
        case_insensitive=False,
    )


def test_high_specificity_anchor_stops_after_first_lexical_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    for relative, text in (
        ("A/Module.bsl", "// BenchmarkLunaBroken\n"),
        ("B/Module.bsl", "// unrelated\n"),
        ("C/Module.bsl", "// BenchmarkLunaBroken tail\n"),
    ):
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    index = native_prefilter_module._NativePrefilterSourceSearchIndex(
        source,
        tmp_path / "cache",
        "j" * 64,
    )
    monkeypatch.setattr(indexed_transport_module, "_COLD_LIVE_SCAN_FILE_THRESHOLD", 2)
    monkeypatch.setattr(indexed_transport_module, "_COLD_LIVE_SCAN_BATCH_FILES", 1)

    def unexpected_git_grep(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("single partial anchor must not collect whole-tree native candidates")

    monkeypatch.setattr(native_prefilter_module, "_run_git_grep", unexpected_git_grep)

    original_read_bytes = Path.read_bytes
    reads: list[str] = []

    def tracked_read_bytes(path: Path) -> bytes:
        reads.append(path.relative_to(source).as_posix())
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", tracked_read_bytes)

    result = index.search(
        "BenchmarkLunaBroken",
        max_results=50,
        case_insensitive=True,
    )

    assert [(match.path.value, match.line) for match in result.matches] == [("A/Module.bsl", 1)]
    assert reads == ["A/Module.bsl"]
    assert not result.refresh.performed


def test_native_prefilter_reads_only_candidates_and_preserves_unicode_fold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    for relative, text in (
        ("A/Module.bsl", "// unrelated\n"),
        ("B/Module.bsl", "// BenchmarK\n"),
        ("C/Module.bsl", "// unrelated tail\n"),
    ):
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    index = native_prefilter_module._NativePrefilterSourceSearchIndex(
        source,
        tmp_path / "cache",
        "k" * 64,
    )
    monkeypatch.setattr(indexed_transport_module, "_COLD_LIVE_SCAN_FILE_THRESHOLD", 2)
    monkeypatch.setattr(
        "integrations.onec_mcp.native_prefilter_transport.shutil.which",
        lambda _name: "git",
    )

    def fake_git_grep(
        executable: str,
        source_root: Path,
        literal: str,
        *,
        case_insensitive: bool,
        cancelled: object,
    ) -> tuple[int, bytes, bytes]:
        del cancelled
        assert executable == "git"
        assert source_root == source
        assert literal == "Benchmar"
        assert case_insensitive
        return 0, b"B/Module.bsl\0", b""

    monkeypatch.setattr(native_prefilter_module, "_run_git_grep", fake_git_grep)

    original_read_bytes = Path.read_bytes
    reads: list[str] = []

    def tracked_read_bytes(path: Path) -> bytes:
        reads.append(path.relative_to(source).as_posix())
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", tracked_read_bytes)

    result = index.search(
        "BenchmarK",
        max_results=50,
        case_insensitive=True,
    )

    assert [(match.path.value, match.line) for match in result.matches] == [("B/Module.bsl", 1)]
    assert reads == ["B/Module.bsl"]
    assert not result.refresh.performed
