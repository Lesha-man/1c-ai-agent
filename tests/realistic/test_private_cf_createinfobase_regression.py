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
    assert '$createExit -ne 0 -or $createNative -ne "0"' in create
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


def test_private_cf_createinfobase_diagnostics_are_copied_before_owned_cleanup() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    copier = text[
        text.index("function Copy-CreateInfobaseDiagnostics") : text.index(
            "function Remove-OwnedRunRoot"
        )
    ]
    catch_start = text.index("catch {\n    $failure = $_")
    finally_start = text.index("finally {", catch_start)
    catch = text[catch_start:finally_start]

    assert '"00-create-infobase.log"' in copier
    assert '"00-create-infobase.result"' in copier
    assert "Copy-Item -LiteralPath $source" in copier
    assert catch.index("Copy-CreateInfobaseDiagnostics") < catch.index("Remove-OwnedRunRoot")
    assert "create_infobase_exit_code = $createExit" in text
    assert "create_infobase_result = $createNative" in text
    assert "$resolvedCf" not in copier
