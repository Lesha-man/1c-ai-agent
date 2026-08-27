from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci" / "smoke-private-cf-source.ps1"


def _script() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_paid_preserved_private_cf_preparation_uses_sha_and_platform_version_cache() -> None:
    text = _script()

    assert '$cacheState = if ($PreservePreparedRun) { "miss" } else { "disabled" }' in text
    assert "$beforeHash = (Get-FileHash -LiteralPath $resolvedCf -Algorithm SHA256)" in text
    assert "$oneCVersion = Get-OneCVersion $oneCExe" in text
    assert "$cache = Get-CachePaths $beforeHash $oneCVersion" in text
    assert "if ($PreservePreparedRun) {" in text
    assert "$cacheHit = Test-PreparedCache $cache $beforeHash" in text
    assert "private-cf-cache" in text
    assert '$CacheMarkerValue = "onec-ai-private-cf-cache-v1"' in text


def test_cache_hit_materializes_fresh_run_without_designer_round_trip() -> None:
    text = _script()
    hit = text.index("if ($cacheHit) {")
    miss = text.index("else {", hit)
    hit_block = text[hit:miss]

    assert "Copy-TreeFast $cache.source $dumpDir" in hit_block
    assert "Copy-TreeFast $cache.infobase $infobaseDir" in hit_block
    assert "Invoke-DesignerPhase" not in hit_block
    assert '"10-load-cf"' in text[miss:]
    assert '"20-update-database"' in text[miss:]
    assert '"30-check-configuration"' in text[miss:]
    assert '"40-dump-source"' in text[miss:]


def test_cache_integrity_is_shape_only_but_owner_cf_keeps_content_sha256() -> None:
    text = _script()
    shape_start = text.index("function Get-TreeShapeFingerprint")
    shape_end = text.index("function Copy-TreeFast", shape_start)
    shape = text[shape_start:shape_end]

    assert '$records.Add("$relative|$($file.Length)")' in shape
    assert "Get-FileHash" not in shape
    assert text.count("Get-FileHash -LiteralPath $resolvedCf -Algorithm SHA256") == 2


def test_cache_publication_is_best_effort_and_does_not_fail_current_run() -> None:
    text = _script()
    start = text.index("function Publish-PreparedCache")
    end = text.index("function Write-PreparedManifest", start)
    publish = text[start:end]

    assert "Copy-TreeFast $dumpDir $stagingSource" in publish
    assert "Copy-TreeFast $infobaseDir $stagingInfobase" in publish
    assert (
        "Trusted private CF cache publication failed; current run will continue uncached."
        in publish
    )


def test_benchmark_temp_and_cache_paths_are_best_effort_defender_exclusions() -> None:
    text = _script()
    start = text.index("function Enable-BenchmarkDefenderExclusions")
    end = text.index("function Get-SanitizedCreateInfobaseResult", start)
    exclusion = text[start:end]

    assert "Add-MpPreference" in exclusion
    assert "Get-MpPreference" in exclusion
    assert 'return "unavailable"' in exclusion
    assert "continuing" in exclusion
    assert '(Join-Path $baseRoot "private-cf-*")' in text
    assert '(Join-Path $baseRoot "private-realistic-*")' in text


def test_private_cf_preparation_script_parses_in_windows_powershell() -> None:
    powershell = shutil.which("powershell")
    if powershell is None:
        pytest.skip("Windows PowerShell is unavailable")
    command = (
        "$tokens=$null; $errors=$null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{SCRIPT}',"
        "[ref]$tokens,[ref]$errors); "
        "if($errors.Count -gt 0){$errors | ForEach-Object { Write-Error $_ }; exit 1}"
    )
    completed = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
