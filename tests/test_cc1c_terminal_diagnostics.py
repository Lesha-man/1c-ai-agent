from __future__ import annotations

import pytest

from integrations.enterprise._cc1c_terminal import _print_process_diagnostics
from integrations.enterprise._types import EnterpriseOutcome
from tools.onec import Diagnostic


def test_browser_failure_process_diagnostics_print_bounded_raw_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    diagnostics = (
        Diagnostic.bounded(
            "enterprise.process-status",
            "started=true exit_code=1 stderr_present=true",
        ),
        Diagnostic.bounded(
            "enterprise.process-output",
            "Enterprise web client/browser connection failed",
            "stdout:\n\nstderr:\nError: net::ERR_CONNECTION_REFUSED",
        ),
    )

    _print_process_diagnostics(EnterpriseOutcome.BROWSER_ERROR, diagnostics)

    output = capsys.readouterr().out
    assert "outcome=browser-error code=enterprise.process-status" in output
    assert "outcome=browser-error code=enterprise.process-output" in output
    assert "Enterprise process diagnostic raw begin" in output
    assert "Error: net::ERR_CONNECTION_REFUSED" in output
    assert "Enterprise process diagnostic raw end" in output


def test_process_diagnostic_log_reports_existing_bounded_truncation(
    capsys: pytest.CaptureFixture[str],
) -> None:
    diagnostic = Diagnostic.bounded(
        "enterprise.process-output",
        "Enterprise web client/browser connection failed",
        "x" * (9 * 1024),
    )
    assert diagnostic.truncated

    _print_process_diagnostics(EnterpriseOutcome.PROTOCOL_ERROR, (diagnostic,))

    output = capsys.readouterr().out
    assert "outcome=protocol-error" in output
    assert "truncated=true" in output
    assert 0 < output.count("x") < 9 * 1024
