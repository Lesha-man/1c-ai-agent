from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci" / "smoke-private-cf-source.ps1"


def test_private_cf_createinfobase_matches_proven_platform_argument_shape() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    create = text[
        text.index('$phase = "00-create-infobase"') : text.index(
            'Invoke-DesignerPhase "10-load-cf"'
        )
    ]

    assert '"/Out", $createLog' in create
    assert '"/DumpResult", $createResult' in create
    assert '"/Out", "`"$createLog`""' not in create
    assert '"/DumpResult", "`"$createResult`""' not in create
    assert "$createNativeRaw = Get-NativeResult $createResult" in create
    assert "$createNative = Get-SanitizedCreateInfobaseResult $createNativeRaw" in create
    assert '$createExit -ne 0 -or $createNativeRaw -ne "0"' in create
    assert "process_exit=$createExit dump_result=$createNative" in create


def test_owned_process_finalizes_state_and_requires_explicit_exit_code() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    owned = text[
        text.index("function Invoke-OwnedProcess") : text.index("function Invoke-DesignerPhase")
    ]

    timed_wait = "$process.WaitForExit($PhaseTimeoutMilliseconds)"
    final_wait = "$process.WaitForExit()"
    refresh = "$process.Refresh()"
    has_exited = "if (-not $process.HasExited)"
    read_exit = "$exitCode = $process.ExitCode"
    null_guard = "if ($null -eq $exitCode)"
    explicit_return = "return [int]$exitCode"

    timed_wait_index = owned.index(timed_wait)
    final_wait_index = owned.index(final_wait)
    refresh_index = owned.index(refresh)
    finalized_has_exited_index = owned.index(has_exited, refresh_index)
    read_exit_index = owned.index(read_exit)
    null_guard_index = owned.index(null_guard)
    explicit_return_index = owned.index(explicit_return)

    assert timed_wait_index < final_wait_index
    assert final_wait_index < refresh_index
    assert refresh_index < finalized_has_exited_index
    assert finalized_has_exited_index < read_exit_index
    assert read_exit_index < null_guard_index
    assert null_guard_index < explicit_return_index
    assert "completed but its process exit code is unavailable" in owned
    assert "return $process.ExitCode" not in owned


def test_private_cf_createinfobase_evidence_is_captured_before_success_cleanup() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    create_start = text.index('$phase = "00-create-infobase"')
    designer = text.index('Invoke-DesignerPhase "10-load-cf"', create_start)
    create = text[create_start:designer]

    materialized = create.index("$createMaterialized = Test-Path")
    capture = create.index("Capture-CreateInfobaseEvidence")

    assert materialized < capture
    assert "Remove-OwnedRunRoot" not in create


def test_private_cf_createinfobase_evidence_cannot_prevent_owned_cleanup() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    helper_start = text.index("function Capture-CreateInfobaseEvidence")
    helper_end = text.index("function Remove-OwnedRunRoot", helper_start)
    helper = text[helper_start:helper_end]

    result_read = helper.index("$script:createNativeRaw = Get-NativeResult $createResult")
    result_sanitize = helper.index(
        "$script:createNative = Get-SanitizedCreateInfobaseResult $script:createNativeRaw"
    )
    log_read = helper.index(
        "$script:createLogTail = Get-SanitizedCreateInfobaseLogTail"
    )
    assert result_read < result_sanitize < log_read
    assert '$script:createNativeRaw = "<unavailable>"' in helper
    assert '$script:createNative = "<unavailable>"' in helper
    assert '"partial"' in helper
    assert '"failed"' in helper
    assert '"success"' in helper

    catch_start = text.index("catch {\n    $failure = $_")
    finally_start = text.index("finally {", catch_start)
    catch = text[catch_start:finally_start]

    capture = catch.index("Capture-CreateInfobaseEvidence")
    cleanup = catch.index("Remove-OwnedRunRoot", capture)

    assert capture < cleanup
    assert '$cleanup = "failed"' in catch
    assert "Copy-CreateInfobaseDiagnostics" not in text


def test_private_cf_createinfobase_result_is_bounded_single_line_and_path_sanitized() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    helper = text[
        text.index("function Get-SanitizedCreateInfobaseResult") : text.index(
            "function Get-SanitizedCreateInfobaseLogTail"
        )
    ]

    assert "$MaxSanitizedCreateResultChars = 256" in text
    assert "[regex]::Escape($sensitivePath)" in helper
    assert '"<redacted-path>"' in helper
    assert r"'[\x00-\x1F\x7F]+'" in helper
    assert "Substring(0, $MaxSanitizedCreateResultChars)" in helper


def test_private_cf_createinfobase_log_tail_is_bounded_and_path_sanitized() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    helper = text[
        text.index("function Get-SanitizedCreateInfobaseLogTail") : text.index(
            "function Capture-CreateInfobaseEvidence"
        )
    ]

    assert "$MaxSanitizedCreateLogChars = 4000" in text
    assert "[regex]::Escape($sensitivePath)" in helper
    assert '"<redacted-path>"' in helper
    assert "$resolvedCf" in helper
    assert "$TrustedRoot" in helper
    assert "$RunRoot" in helper
    assert "$infobaseDir" in helper
    assert "$dumpDir" in helper
    assert "Substring($text.Length - $MaxSanitizedCreateLogChars)" in helper


def test_private_cf_summary_contains_only_sanitized_create_evidence() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    summary = text[text.rindex("[ordered]@{") :]

    assert "create_infobase_exit_code = $createExit" in summary
    assert "create_infobase_result = $createNative" in summary
    assert "create_infobase_evidence = $createEvidenceStatus" in summary
    assert "create_infobase_log_tail = $createLogTail" in summary
    assert "summary_persistence=$summaryPersistence" in text
    assert "00-create-infobase.log" not in summary
    assert "$resolvedCf" not in summary


def test_private_cf_diagnostics_finalizer_is_wired_to_terminal_gates() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    finalizer_start = text.index("function Complete-PrivateCfDiagnostics")
    lifecycle_start = text.index("try {\n    $beforeHash", finalizer_start)
    finalizer = text[finalizer_start:lifecycle_start]

    persistence_failure = finalizer.index('$persistence = "failed"')
    deferred_cleanup = finalizer.index(
        'if ($persistence -eq "failed" -and $CleanupState -eq "deferred")'
    )
    remove = finalizer.index("Remove-OwnedRunRoot $OwnedRunRoot", deferred_cleanup)
    cleanup_failure = finalizer.index('$CleanupState = "failed"', remove)
    assert persistence_failure < deferred_cleanup < remove < cleanup_failure

    finally_start = text.index("finally {", lifecycle_start)
    diagnostics = text.index('Write-Host "Private CF diagnostics:', finally_start)
    final = text[finally_start:diagnostics]
    assert "Complete-PrivateCfDiagnostics" in final
    assert "$summaryPersistence = [string]$completion.summary_persistence" in final
    assert "$cleanup = [string]$completion.cleanup" in final

    cleanup_gate = text.index('if ($cleanup -notin @("success", "deferred"))', diagnostics)
    persistence_gate = text.index('if ($summaryPersistence -eq "failed")', cleanup_gate)
    assert diagnostics < cleanup_gate < persistence_gate


@pytest.mark.integration
@pytest.mark.onec
def test_private_cf_summary_persistence_failure_executes_owned_cleanup(tmp_path: Path) -> None:
    powershell = (
        shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
    )
    if powershell is None:
        pytest.skip("PowerShell is required for the private-CF lifecycle fault injection")

    harness = tmp_path / "private-cf-lifecycle-fault.ps1"
    harness.write_text(
        r"""$ErrorActionPreference = "Stop"
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    $env:LIFECYCLE_SCRIPT,
    [ref]$tokens,
    [ref]$errors
)
if ($errors.Count -ne 0) {
    throw "Private-CF lifecycle script does not parse."
}
foreach ($name in @(
    "Get-NativeResult",
    "Get-SanitizedCreateInfobaseResult",
    "Get-SanitizedCreateInfobaseLogTail",
    "Capture-CreateInfobaseEvidence",
    "Assert-TreeHasNoLinksAndMeasure",
    "Remove-OwnedRunRoot",
    "Complete-PrivateCfDiagnostics"
)) {
    $definition = $ast.Find(
        {
            param($node)
            $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
                $node.Name -eq $name
        },
        $true
    )
    if ($null -eq $definition) {
        throw "Missing lifecycle function: $name"
    }
    Invoke-Expression $definition.Extent.Text
}

$script:ReparsePoint = [IO.FileAttributes]::ReparsePoint
$script:RunMarkerName = ".onec-ai-private-cf-run"
$script:RunMarkerValue = "onec-ai-private-cf-run-v1"
$script:MaxSanitizedCreateResultChars = 256
$script:MaxSanitizedCreateLogChars = 4000
$script:resolvedCf = Join-Path $env:LIFECYCLE_TEMP "private.cf"
$script:TrustedRoot = $env:LIFECYCLE_TEMP
$script:RunRoot = Join-Path $env:LIFECYCLE_TEMP "capture-run"
$script:infobaseDir = Join-Path $script:RunRoot "infobase"
$script:dumpDir = Join-Path $script:RunRoot "source"
$script:createResult = Join-Path $env:LIFECYCLE_TEMP "create.result"
$script:createLog = Join-Path $env:LIFECYCLE_TEMP "create.log"
$script:createNativeRaw = "<not-run>"
$script:createNative = "<not-run>"
$script:createLogTail = ""
$script:createEvidenceStatus = "not-run"
Set-Content -LiteralPath $script:createResult -Value ("failure" + [Environment]::NewLine + $script:resolvedCf)
Set-Content -LiteralPath $script:createLog -Value ("log " + $script:resolvedCf)
Capture-CreateInfobaseEvidence
if ($script:createEvidenceStatus -ne "success") {
    throw "Failure-path CREATEINFOBASE evidence was not captured."
}
if (
    $script:createNative.Contains($script:resolvedCf) -or
    $script:createNative.Contains([Environment]::NewLine) -or
    $script:createNative.Length -gt $script:MaxSanitizedCreateResultChars
) {
    throw "Failure-path DumpResult was not bounded and sanitized."
}
if ($script:createLogTail.Contains($script:resolvedCf)) {
    throw "Failure-path CREATEINFOBASE log was not path-redacted."
}
Write-Output "create_failure_evidence_capture=passed"

$owned = Join-Path $env:LIFECYCLE_TEMP "owned-run"
New-Item -ItemType Directory -Path $owned | Out-Null
Set-Content `
    -LiteralPath (Join-Path $owned $script:RunMarkerName) `
    -Value $script:RunMarkerValue `
    -Encoding ASCII `
    -NoNewline
Set-Content -LiteralPath (Join-Path $owned "private-state.bin") -Value "private-state"

# Use a regular file as EvidenceDir. Join-Path succeeds, but Set-Content of a
# child beneath that file fails deterministically after the owned state exists.
$blockedEvidence = Join-Path $env:LIFECYCLE_TEMP "blocked-evidence"
Set-Content -LiteralPath $blockedEvidence -Value "not-a-directory"
$summary = [ordered]@{
    schema_version = 1
    cleanup = "deferred"
    create_infobase_log_tail = "<redacted-path>"
}
$result = Complete-PrivateCfDiagnostics `
    -EvidenceDir $blockedEvidence `
    -OwnedRunRoot $owned `
    -Summary $summary `
    -CleanupState "deferred"

if ([string]$result.summary_persistence -ne "failed") {
    throw "Fault injection did not report summary persistence failure."
}
if ([string]$result.cleanup -ne "success") {
    throw "Owned cleanup did not succeed after summary persistence failure."
}
if (Test-Path -LiteralPath $owned) {
    throw "Owned private-CF run survived summary persistence failure."
}
Write-Output "lifecycle_fault_injection=passed"
""",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["LIFECYCLE_SCRIPT"] = str(SCRIPT)
    env["LIFECYCLE_TEMP"] = str(tmp_path)
    completed = subprocess.run(
        [powershell, "-NoProfile", "-File", str(harness)],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "create_failure_evidence_capture=passed" in completed.stdout
    assert "lifecycle_fault_injection=passed" in completed.stdout
    assert not (tmp_path / "owned-run").exists()
