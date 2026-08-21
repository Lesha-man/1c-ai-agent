from __future__ import annotations

from pathlib import Path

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
    assert "$createNative = Get-NativeResult $createResult" in create
    assert "process_exit=$createExit dump_result=$createNative" in create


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

    assert "try {" in helper
    assert "$script:createLogTail = Get-SanitizedCreateInfobaseLogTail" in helper
    assert '$script:createEvidenceStatus = "success"' in helper
    assert '$script:createEvidenceStatus = "failed"' in helper
    assert '$script:createLogTail = ""' in helper

    catch_start = text.index("catch {\n    $failure = $_")
    finally_start = text.index("finally {", catch_start)
    catch = text[catch_start:finally_start]

    capture = catch.index("Capture-CreateInfobaseEvidence")
    cleanup = catch.index("Remove-OwnedRunRoot", capture)

    assert capture < cleanup
    assert '$cleanup = "failed"' in catch
    assert "Copy-CreateInfobaseDiagnostics" not in text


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


def test_private_cf_summary_failure_cleans_deferred_prepared_run() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    finally_start = text.index("finally {")
    final = text[finally_start:]

    persistence_failure = final.index('$summaryPersistence = "failed"')
    deferred_cleanup = final.index(
        'if ($summaryPersistence -eq "failed" -and $cleanup -eq "deferred")'
    )
    remove = final.index("Remove-OwnedRunRoot", deferred_cleanup)
    cleanup_failure = final.index('$cleanup = "failed"', remove)
    diagnostics = final.index('Write-Host "Private CF diagnostics:', cleanup_failure)
    cleanup_gate = final.index('if ($cleanup -notin @("success", "deferred"))', diagnostics)
    persistence_gate = final.index('if ($summaryPersistence -eq "failed")', cleanup_gate)

    assert persistence_failure < deferred_cleanup < remove < cleanup_failure
    assert cleanup_failure < diagnostics < cleanup_gate < persistence_gate
