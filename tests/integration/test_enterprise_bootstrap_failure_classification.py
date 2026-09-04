from __future__ import annotations

from integrations.enterprise._cc1c_process import TreeProcessOutcome
from integrations.enterprise.local_backend import _bootstrap_failure_classes


def test_bootstrap_failure_classes_pinned_download_without_echoing_output() -> None:
    secret = "DO-NOT-ECHO-BOOTSTRAP-DETAIL"
    outcome = TreeProcessOutcome(
        started=True,
        exit_code=1,
        stderr=(
            "Repository pinned HTTPS download failed with exit code 1\n"
            f"private detail: {secret}"
        ),
    )

    classes = _bootstrap_failure_classes(outcome)

    assert classes == ("pinned-download",)
    assert secret not in repr(classes)


def test_bootstrap_failure_classes_playwright_timeout() -> None:
    outcome = TreeProcessOutcome(
        started=True,
        exit_code=None,
        stderr="Playwright Chromium bootstrap failed with exit code 1",
        timed_out=True,
        termination_confirmed=False,
    )

    assert _bootstrap_failure_classes(outcome) == (
        "playwright-install",
        "timeout",
        "termination-unconfirmed",
    )


def test_bootstrap_failure_classes_unknown_nonzero_exit_is_bounded() -> None:
    outcome = TreeProcessOutcome(
        started=True,
        exit_code=23,
        stderr="unclassified bootstrap implementation detail",
    )

    assert _bootstrap_failure_classes(outcome) == ("process-exit",)
