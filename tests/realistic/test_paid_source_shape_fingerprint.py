from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts" / "ci" / "run-private-realistic-paid.ps1"


def test_paid_source_shape_fingerprint_uses_path_and_size_only() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    start = text.index("function Get-TreeFingerprint")
    end = text.index("function Remove-OwnedPreparedRun")
    fingerprint = text[start:end]

    assert "Get-FileHash" not in fingerprint
    assert "Sort-Object FullName" in fingerprint
    assert '$records.Add("$relative|$($file.Length)")' in fingerprint
    assert "$totalBytes += [int64]$file.Length" in fingerprint
    assert "Private realistic source contains a reparse point." in fingerprint
    assert "Private realistic source is empty." in fingerprint


def test_paid_source_shape_is_compared_before_and_after_candidate() -> None:
    text = RUNNER.read_text(encoding="utf-8")

    before = text.index("$sourceBefore = Get-TreeFingerprint $sourceRoot")
    candidate = text.index("run-realistic-benchmark.py")
    after = text.index("$sourceAfter = Get-TreeFingerprint $sourceRoot")
    assert before < candidate < after
    assert "$sourceAfter.sha256 -ne $sourceBefore.sha256" in text
    assert "$sourceAfter.file_count -ne $sourceBefore.file_count" in text
    assert "$sourceAfter.total_bytes -ne $sourceBefore.total_bytes" in text


def test_owner_cf_still_uses_content_sha256_before_and_after_candidate() -> None:
    text = RUNNER.read_text(encoding="utf-8")

    assert (
        "$currentCfHash = (Get-FileHash -LiteralPath $ExpectedCfPath -Algorithm SHA256)"
        in text
    )
    assert (
        "$finalCfHash = (Get-FileHash -LiteralPath $ExpectedCfPath -Algorithm SHA256)"
        in text
    )
