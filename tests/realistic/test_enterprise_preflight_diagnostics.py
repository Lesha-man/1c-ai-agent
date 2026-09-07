from __future__ import annotations

from types import SimpleNamespace

from scripts.run_realistic_native_dump_probe import _safe_enterprise_classification


def _diagnostic(code: str, message: str, raw_excerpt: str = "") -> SimpleNamespace:
    return SimpleNamespace(code=code, message=message, raw_excerpt=raw_excerpt)


def test_enterprise_preflight_extracts_safe_process_exit_without_echoing_raw_output() -> None:
    secret = "C:/private/browser/profile/secret"
    result = SimpleNamespace(
        diagnostics=(
            _diagnostic(
                "enterprise.process-status",
                (
                    "started=true exit_code=3221225781 timed_out=false cancelled=false "
                    "termination_confirmed=true stdout_present=false stderr_present=true"
                ),
            ),
            _diagnostic(
                "enterprise.process-output",
                "Enterprise web client/browser connection failed",
                f"browser failed at {secret}",
            ),
        ),
        failure=SimpleNamespace(message="Enterprise web client/browser connection failed"),
    )

    classification = _safe_enterprise_classification(result)

    assert classification.process_status_present
    assert classification.process_exit_code == "3221225781"
    assert classification.stderr_present
    assert secret not in repr(classification)


def test_enterprise_preflight_classifies_allowlisted_node_and_browser_failures() -> None:
    module = SimpleNamespace(
        diagnostics=(
            _diagnostic("enterprise.process-output", "failed", "Error [ERR_MODULE_NOT_FOUND]"),
        ),
        failure=None,
    )
    launch = SimpleNamespace(
        diagnostics=(
            _diagnostic(
                "enterprise.process-output",
                "failed",
                "browserType.launch: Failed to launch browser",
            ),
        ),
        failure=None,
    )

    assert _safe_enterprise_classification(module).failure_signature == "node-module-not-found"
    assert _safe_enterprise_classification(launch).failure_signature == "browser-launch"
