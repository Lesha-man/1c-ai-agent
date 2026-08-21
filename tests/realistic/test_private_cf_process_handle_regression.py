from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci" / "smoke-private-cf-source.ps1"


def test_owned_process_caches_native_handle_before_waiting_for_exit() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    owned = text[
        text.index("function Invoke-OwnedProcess") : text.index("function Invoke-DesignerPhase")
    ]

    start = owned.index("$process = Start-Process")
    handle = owned.index("$processHandle = $process.Handle")
    handle_guard = owned.index("$processHandle -eq [IntPtr]::Zero")
    timed_wait = owned.index("$process.WaitForExit($PhaseTimeoutMilliseconds)")
    exit_code = owned.index("$exitCode = $process.ExitCode")

    assert start < handle < handle_guard < timed_wait < exit_code
    assert "-PassThru" in owned
    assert "-NoNewWindow" in owned
    assert "could not cache its native process handle" in owned
    assert "returned an invalid native process handle" in owned


def test_create_infobase_failure_diagnostics_are_sanitized_and_actionable() -> None:
    text = SCRIPT.read_text(encoding="utf-8")

    assert "create_infobase_materialized = $createMaterialized" in text
    assert "CREATEINFOBASE sanitized failure:" in text
    assert "process_exit={0}" in text
    assert "dump_result={1}" in text
    assert "materialized={2}" in text

    failure = text[text.index('if ($null -ne $failure) {') :]
    assert "$resolvedCf" not in failure
    assert "$createLog" not in failure
    assert "$createResult" not in failure
