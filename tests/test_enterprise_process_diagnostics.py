from __future__ import annotations

from integrations.enterprise._cc1c_process import TreeProcessOutcome
from integrations.enterprise._cc1c_terminal import process_diagnostics


def test_enterprise_process_diagnostics_expose_safe_status_separately_from_raw_output() -> None:
    secret = "C:/private/browser/profile/secret-user-data"
    process = TreeProcessOutcome(
        started=True,
        exit_code=-1073741515,
        stderr=f"browser failed at {secret}",
        termination_confirmed=True,
    )

    diagnostics = process_diagnostics(process, "browser launch failed")

    assert diagnostics[0].code == "enterprise.process-status"
    assert "started=true" in diagnostics[0].message
    assert "exit_code=-1073741515" in diagnostics[0].message
    assert "stderr_present=true" in diagnostics[0].message
    assert secret not in diagnostics[0].message
    assert diagnostics[0].raw_excerpt == ""
    assert diagnostics[1].code == "enterprise.process-output"
    assert secret in diagnostics[1].raw_excerpt


def test_enterprise_process_diagnostics_keep_status_when_process_has_no_output() -> None:
    diagnostics = process_diagnostics(
        TreeProcessOutcome(started=False, exit_code=None),
        "process did not start",
    )

    assert len(diagnostics) == 1
    assert diagnostics[0].code == "enterprise.process-status"
    assert "started=false" in diagnostics[0].message
    assert "exit_code=none" in diagnostics[0].message
    assert "stdout_present=false" in diagnostics[0].message
    assert "stderr_present=false" in diagnostics[0].message
