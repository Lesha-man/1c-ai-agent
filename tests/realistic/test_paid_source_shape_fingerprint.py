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


def test_post_candidate_source_fingerprint_is_bounded_by_baseline_shape() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    start = text.index("function Get-TreeFingerprint")
    end = text.index("function Clear-ReadOnlyAttribute")
    fingerprint = text[start:end]

    assert "[int64]$MaxEntries = 0" in fingerprint
    assert "[int64]$MaxTotalBytes = 0" in fingerprint
    assert "$entryCount++" in fingerprint
    assert "$entryCount -gt $MaxEntries" in fingerprint
    assert "$totalBytes -gt $MaxTotalBytes" in fingerprint
    assert 'throw "Private realistic source exceeded trusted shape bounds."' in fingerprint
    assert "entry_count = $entryCount" in fingerprint

    after = text.index("$sourceAfter = Get-TreeFingerprint")
    after_block = text[after : text.index("$finalCfItem", after)]
    assert "-MaxEntries ([int64]$sourceBefore.entry_count)" in after_block
    assert "-MaxTotalBytes ([int64]$sourceBefore.total_bytes)" in after_block


def test_post_candidate_integrity_and_cleanup_have_separate_deadlines() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    fingerprint_start = text.index("function Get-TreeFingerprint")
    fingerprint_end = text.index("function Clear-ReadOnlyAttribute")
    fingerprint = text[fingerprint_start:fingerprint_end]
    cleanup_start = text.index("function Remove-TreeWithoutFollowingReparsePoints")
    cleanup_end = text.index("function Remove-OwnedPreparedRun")
    cleanup = text[cleanup_start:cleanup_end]
    owned_start = cleanup_end
    owned_end = text.index("function Remove-RunOwnedLocalState")
    owned = text[owned_start:owned_end]
    local_start = owned_end
    local_end = text.index("function Get-RunOwnedFileLength")
    local = text[local_start:local_end]

    assert "$IntegrityTimeoutSeconds = 180" in text
    assert "$CleanupTimeoutSeconds = 300" in text
    assert "[DateTime]$DeadlineUtc = [DateTime]::MaxValue" in fingerprint
    assert "Assert-CleanupDeadline $DeadlineUtc" in fingerprint
    assert "[DateTime]$DeadlineUtc = [DateTime]::MaxValue" in cleanup
    assert "Assert-CleanupDeadline $DeadlineUtc" in cleanup
    assert "-DeadlineUtc $DeadlineUtc" in owned
    assert "-DeadlineUtc $DeadlineUtc" in local

    outer_finally = text.index(
        "finally {\n    $integrityDeadlineUtc = "
        "[DateTime]::UtcNow.AddSeconds($IntegrityTimeoutSeconds)"
    )
    final_block = text[outer_finally:]
    after = final_block.index("$sourceAfter = Get-TreeFingerprint")
    after_block = final_block[after : final_block.index("$finalCfItem", after)]
    assert "-DeadlineUtc $integrityDeadlineUtc" in after_block

    integrity_start = final_block.index(
        "if (-not (Test-Path -LiteralPath $sourceRoot -PathType Container))"
    )
    integrity_catch = final_block.index("catch {", integrity_start)
    cleanup_deadline = final_block.index(
        "$cleanupDeadlineUtc = [DateTime]::UtcNow.AddSeconds($CleanupTimeoutSeconds)",
        integrity_catch,
    )
    owned_call = final_block.index("Remove-OwnedPreparedRun -RunRoot", cleanup_deadline)
    assert integrity_start < integrity_catch < cleanup_deadline < owned_call
    assert (
        "Remove-OwnedPreparedRun -RunRoot $runRoot -RunnerTemp $runnerTemp "
        "-DeadlineUtc $cleanupDeadlineUtc"
    ) in final_block[cleanup_deadline:]
    assert (
        "Remove-RunOwnedLocalState -Path $localPath -RunnerTemp $runnerTemp "
        "-DeadlineUtc $cleanupDeadlineUtc"
    ) in final_block[cleanup_deadline:]


def test_paid_source_shape_is_compared_before_and_after_candidate() -> None:
    text = RUNNER.read_text(encoding="utf-8")

    before = text.index("$sourceBefore = Get-TreeFingerprint $sourceRoot")
    candidate = text.index("run-realistic-benchmark.py")
    after = text.index("$sourceAfter = Get-TreeFingerprint")
    assert before < candidate < after
    assert "-not (Test-Path -LiteralPath $sourceRoot -PathType Container)" in text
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
    assert "Remove-TreeWithoutFollowingReparsePoints `" in owned
    assert "-Root $run `" in owned
    assert "-PreserveFile $marker `" in owned
    assert "[IO.Directory]::EnumerateFileSystemEntries" in delete
    assert "Run-owned cleanup tree contains a reparse point." in delete
    assert "[IO.File]::Delete" in delete
    assert "[IO.Directory]::Delete" in delete


def test_owned_cleanup_bounds_marker_before_reading_its_content() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    start = text.index("function Remove-OwnedPreparedRun")
    end = text.index("function Remove-RunOwnedLocalState")
    owned = text[start:end]

    assert "$MaxRunMarkerBytes = 128" in text
    length_check = owned.index("[int64]$markerItem.Length -gt $MaxRunMarkerBytes")
    deadline_check = owned.index("Assert-CleanupDeadline $DeadlineUtc", length_check)
    marker_read = owned.index("[IO.File]::ReadAllText($marker).Trim()", deadline_check)
    assert length_check < deadline_check < marker_read
    assert "Get-Content -LiteralPath $marker -Raw" not in owned
    assert 'throw "Private CF prepared run ownership marker is invalid."' in owned


def test_owner_cf_uses_baseline_length_before_deadline_bounded_post_hash() -> None:
    text = RUNNER.read_text(encoding="utf-8")

    before_item = text.index("$cfItemBefore = Get-Item -LiteralPath $ExpectedCfPath")
    before_length = text.index("$cfLengthBefore = [int64]$cfItemBefore.Length", before_item)
    before_hash = text.index(
        "$currentCfHash = (Get-FileHash -LiteralPath $ExpectedCfPath -Algorithm SHA256)",
        before_length,
    )
    after_item = text.index("$finalCfItem = Get-Item -LiteralPath $ExpectedCfPath")
    after_length = text.index("[int64]$finalCfItem.Length -ne $cfLengthBefore", after_item)
    after_hash = text.index("$finalCfHash = Get-DeadlineBoundedFileSha256", after_length)

    assert before_item < before_length < before_hash < after_item < after_length < after_hash
    assert "$cfItemBefore.Attributes -band $ReparsePoint" in text[before_item:before_hash]
    assert "$finalCfItem.Attributes -band $ReparsePoint" in text[after_item:after_hash]
    post_hash_block = text[after_hash : text.index("if ($finalCfHash -ne $cfHash)", after_hash)]
    assert "-DeadlineUtc $integrityDeadlineUtc" in post_hash_block
    assert 'throw "Owner CF changed during candidate execution."' in text[after_item:]
