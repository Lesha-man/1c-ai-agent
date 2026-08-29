from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts" / "ci" / "run-private-realistic-paid.ps1"


def test_paid_source_shape_fingerprint_uses_path_and_size_only() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    start = text.index("function Get-TreeFingerprint")
    end = text.index("function Clear-ReadOnlyAttribute")
    fingerprint = text[start:end]

    assert "Get-FileHash" not in fingerprint
    assert "Get-ChildItem" not in fingerprint
    assert "Sort-Object" not in fingerprint
    assert "[IO.Directory]::EnumerateFileSystemEntries" in fingerprint
    assert "$records.Sort([StringComparer]::Ordinal)" in fingerprint
    assert '$records.Add("$relative|$length")' in fingerprint
    assert "$totalBytes += $length" in fingerprint
    assert "TransformBlock" in fingerprint
    assert "TransformFinalBlock" in fingerprint
    assert "Private realistic source contains a reparse point." in fingerprint
    assert "Private realistic source is empty." in fingerprint


def test_paid_source_shape_is_compared_before_and_after_candidate() -> None:
    text = RUNNER.read_text(encoding="utf-8")

    before = text.index("$sourceBefore = Get-TreeFingerprint $sourceRoot")
    candidate = text.index("run-realistic-benchmark.py")
    after = text.index("$sourceAfter = Get-TreeFingerprint $sourceRoot")
    assert before < candidate < after
    assert '-not (Test-Path -LiteralPath $sourceRoot -PathType Container)' in text
    assert 'throw "Candidate changed the trusted prepared source."' in text
    assert "$sourceAfter.sha256 -ne $sourceBefore.sha256" in text
    assert "$sourceAfter.file_count -ne $sourceBefore.file_count" in text
    assert "$sourceAfter.total_bytes -ne $sourceBefore.total_bytes" in text


def test_owned_cleanup_is_one_pass_and_does_not_refingerprint_run_tree() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    owned_start = text.index("function Remove-OwnedPreparedRun")
    owned_end = text.index("function Remove-RunOwnedLocalState")
    owned = text[owned_start:owned_end]
    delete_start = text.index("function Remove-TreeWithoutFollowingReparsePoints")
    delete_end = text.index("function Remove-OwnedPreparedRun")
    delete = text[delete_start:delete_end]

    assert "Get-TreeFingerprint" not in owned
    assert "RunMarkerName" in owned
    assert "RunMarkerValue" in owned
    assert "Remove-TreeWithoutFollowingReparsePoints -Root $run -PreserveFile $marker" in owned
    assert "[IO.Directory]::EnumerateFileSystemEntries" in delete
    assert "Run-owned cleanup tree contains a reparse point." in delete
    assert "[IO.File]::Delete" in delete
    assert "[IO.Directory]::Delete" in delete


def test_owner_cf_still_uses_content_sha256_before_and_after_candidate() -> None:
    text = RUNNER.read_text(encoding="utf-8")

    assert "$currentCfHash = (Get-FileHash -LiteralPath $ExpectedCfPath -Algorithm SHA256)" in text
    assert "$finalCfHash = (Get-FileHash -LiteralPath $ExpectedCfPath -Algorithm SHA256)" in text
