from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts" / "ci" / "run-private-realistic-paid.ps1"


def _runner_text() -> str:
    return RUNNER.read_text(encoding="utf-8")


def _section(text: str, start: str, end: str) -> str:
    start_index = text.index(start)
    return text[start_index : text.index(end, start_index)]


def test_trusted_failure_messages_map_only_to_allowlisted_codes() -> None:
    text = _runner_text()
    mapping = _section(
        text,
        "$FailureDiagnosticCodes = @{",
        "\n}\n\nfunction Get-FullPath",
    )
    pairs = dict(
        re.findall(r'^[ \t]*"([^"\r\n]+)" = "([^"\r\n]+)"
    )

    assert pairs == {
        "Trusted paid-budget broker exited during startup.": "broker-startup-exit",
        "Timed out starting trusted paid-budget broker.": "broker-startup-timeout",
        "Trusted broker returned an invalid loopback endpoint.": "broker-endpoint-invalid",
        "Candidate realistic benchmark did not produce its machine report.": (
            "candidate-report-missing"
        ),
        "Candidate report product commit differs from the trusted SHA.": (
            "candidate-product-sha-mismatch"
        ),
        "Candidate report source profile differs from trusted private source.": (
            "candidate-source-profile-mismatch"
        ),
        "Candidate report CF hash differs from trusted private source.": (
            "candidate-cf-hash-mismatch"
        ),
        "Private realistic benchmark must score 5..10 tasks.": (
            "candidate-task-count-invalid"
        ),
        "Candidate realistic benchmark terminated unexpectedly.": (
            "candidate-unexpected-exit"
        ),
        "Candidate benchmark exit code disagrees with harness_passed.": (
            "candidate-exit-report-mismatch"
        ),
        "Trusted paid-budget broker limits differ from requested limits.": (
            "broker-limit-mismatch"
        ),
        "Candidate paid-budget report differs from trusted limits.": (
            "candidate-budget-limit-mismatch"
        ),
        "Candidate model dispatch count differs from trusted transport count.": (
            "candidate-dispatch-count-mismatch"
        ),
        "Trusted paid-budget broker exceeded a hard limit.": (
            "broker-hard-limit-exceeded"
        ),
        "Candidate follow-up task id is unsafe.": "candidate-follow-up-id-invalid",
        "Candidate follow-up category is unsupported.": (
            "candidate-follow-up-category-invalid"
        ),
        "Candidate follow-up list exceeds the task bound.": (
            "candidate-follow-up-count-invalid"
        ),
    }


def test_unknown_failures_collapse_without_emitting_exception_text() -> None:
    function = _section(
        _runner_text(),
        "function Write-SanitizedFailureDiagnostic",
        "\n}\n\nif ($ProductCommit",
    )

    assert '$code = "trusted-validation-failure"' in function
    assert "$FailureDiagnosticCodes.ContainsKey($message)" in function
    assert "$code = [string]$FailureDiagnosticCodes[$message]" in function
    assert 'Write-Host "Paid benchmark diagnostic: code=$code"' in function
    host_lines = [line for line in function.splitlines() if "Write-Host" in line]
    assert host_lines
    assert all("$message" not in line for line in host_lines)
    assert all("$Failure" not in line for line in host_lines)
    assert "Get-Content" not in function
    assert "Get-Item" not in function


def test_broker_stop_reason_and_usage_are_bounded_before_output() -> None:
    text = _runner_text()
    allowed = _section(
        text,
        "$AllowedBrokerStopReasons = @(",
        "\n)\n$FailureDiagnosticCodes",
    )
    reasons = re.findall(r'^[ \t]*"([^"\r\n]+)"
    assert reasons == [
        "max-model-turns",
        "max-paid-input-tokens",
        "max-paid-output-tokens",
        "request-input-reservation-exceeds-budget",
        "provider-output-limit-exceeds-reservation",
    ]

    function = _section(
        text,
        "function Write-SanitizedFailureDiagnostic",
        "\n}\n\nif ($ProductCommit",
    )
    assert "$stopReason -notin $AllowedBrokerStopReasons" in function
    assert (
        '$stopReason = if ([string]::IsNullOrWhiteSpace($stopReason)) '
        '{ "none" } else { "other" }'
    ) in function
    assert "[int64]$ProxyState.dispatched_calls" in function
    assert "[int64]$ProxyState.prevented_calls" in function
    assert "[int64]$ProxyState.charged.input_tokens" in function
    assert "[int64]$ProxyState.charged.output_tokens" in function
    assert "Paid benchmark broker usage: unavailable" in function
    assert "OPENAI_API_KEY" not in function
    assert "DEEPSEEK_API_KEY" not in function
    assert "OPENAI_PROXY_URL" not in function
, mapping, flags=re.MULTILINE)
    )

    assert pairs == {
        "Trusted paid-budget broker exited during startup.": "broker-startup-exit",
        "Timed out starting trusted paid-budget broker.": "broker-startup-timeout",
        "Trusted broker returned an invalid loopback endpoint.": "broker-endpoint-invalid",
        "Candidate realistic benchmark did not produce its machine report.": (
            "candidate-report-missing"
        ),
        "Candidate report product commit differs from the trusted SHA.": (
            "candidate-product-sha-mismatch"
        ),
        "Candidate report source profile differs from trusted private source.": (
            "candidate-source-profile-mismatch"
        ),
        "Candidate report CF hash differs from trusted private source.": (
            "candidate-cf-hash-mismatch"
        ),
        "Private realistic benchmark must score 5..10 tasks.": (
            "candidate-task-count-invalid"
        ),
        "Candidate realistic benchmark terminated unexpectedly.": (
            "candidate-unexpected-exit"
        ),
        "Candidate benchmark exit code disagrees with harness_passed.": (
            "candidate-exit-report-mismatch"
        ),
        "Trusted paid-budget broker limits differ from requested limits.": (
            "broker-limit-mismatch"
        ),
        "Candidate paid-budget report differs from trusted limits.": (
            "candidate-budget-limit-mismatch"
        ),
        "Candidate model dispatch count differs from trusted transport count.": (
            "candidate-dispatch-count-mismatch"
        ),
        "Trusted paid-budget broker exceeded a hard limit.": (
            "broker-hard-limit-exceeded"
        ),
        "Candidate follow-up task id is unsafe.": "candidate-follow-up-id-invalid",
        "Candidate follow-up category is unsupported.": (
            "candidate-follow-up-category-invalid"
        ),
        "Candidate follow-up list exceeds the task bound.": (
            "candidate-follow-up-count-invalid"
        ),
    }


def test_unknown_failures_collapse_without_emitting_exception_text() -> None:
    function = _section(
        _runner_text(),
        "function Write-SanitizedFailureDiagnostic",
        "\n}\n\nif ($ProductCommit",
    )

    assert '$code = "trusted-validation-failure"' in function
    assert "$FailureDiagnosticCodes.ContainsKey($message)" in function
    assert '$code = [string]$FailureDiagnosticCodes[$message]' in function
    assert 'Write-Host "Paid benchmark diagnostic: code=$code"' in function
    host_lines = [line for line in function.splitlines() if "Write-Host" in line]
    assert host_lines
    assert all("$message" not in line for line in host_lines)
    assert all("$Failure" not in line for line in host_lines)
    assert "Get-Content" not in function
    assert "Get-Item" not in function


def test_broker_stop_reason_and_usage_are_bounded_before_output() -> None:
    text = _runner_text()
    allowed = _section(
        text,
        "$AllowedBrokerStopReasons = @(",
        "\n)\n$FailureDiagnosticCodes",
    )
    reasons = re.findall(r'^\s*"([^"]+)"$', allowed, flags=re.MULTILINE)
    assert reasons == [
        "max-model-turns",
        "max-paid-input-tokens",
        "max-paid-output-tokens",
        "request-input-reservation-exceeds-budget",
        "provider-output-limit-exceeds-reservation",
    ]

    function = _section(
        text,
        "function Write-SanitizedFailureDiagnostic",
        "\n}\n\nif ($ProductCommit",
    )
    assert "$stopReason -notin $AllowedBrokerStopReasons" in function
    assert (
        '$stopReason = if ([string]::IsNullOrWhiteSpace($stopReason)) '
        '{ "none" } else { "other" }'
    ) in function
    assert "[int64]$ProxyState.dispatched_calls" in function
    assert "[int64]$ProxyState.prevented_calls" in function
    assert "[int64]$ProxyState.charged.input_tokens" in function
    assert "[int64]$ProxyState.charged.output_tokens" in function
    assert "Paid benchmark broker usage: unavailable" in function
    assert "OPENAI_API_KEY" not in function
    assert "DEEPSEEK_API_KEY" not in function
    assert "OPENAI_PROXY_URL" not in function
, allowed, flags=re.MULTILINE)
    assert reasons == [
        "max-model-turns",
        "max-paid-input-tokens",
        "max-paid-output-tokens",
        "request-input-reservation-exceeds-budget",
        "provider-output-limit-exceeds-reservation",
    ]

    function = _section(
        text,
        "function Write-SanitizedFailureDiagnostic",
        "\n}\n\nif ($ProductCommit",
    )
    assert "$stopReason -notin $AllowedBrokerStopReasons" in function
    assert (
        '$stopReason = if ([string]::IsNullOrWhiteSpace($stopReason)) '
        '{ "none" } else { "other" }'
    ) in function
    assert "[int64]$ProxyState.dispatched_calls" in function
    assert "[int64]$ProxyState.prevented_calls" in function
    assert "[int64]$ProxyState.charged.input_tokens" in function
    assert "[int64]$ProxyState.charged.output_tokens" in function
    assert "Paid benchmark broker usage: unavailable" in function
    assert "OPENAI_API_KEY" not in function
    assert "DEEPSEEK_API_KEY" not in function
    assert "OPENAI_PROXY_URL" not in function
, mapping, flags=re.MULTILINE)
    )

    assert pairs == {
        "Trusted paid-budget broker exited during startup.": "broker-startup-exit",
        "Timed out starting trusted paid-budget broker.": "broker-startup-timeout",
        "Trusted broker returned an invalid loopback endpoint.": "broker-endpoint-invalid",
        "Candidate realistic benchmark did not produce its machine report.": (
            "candidate-report-missing"
        ),
        "Candidate report product commit differs from the trusted SHA.": (
            "candidate-product-sha-mismatch"
        ),
        "Candidate report source profile differs from trusted private source.": (
            "candidate-source-profile-mismatch"
        ),
        "Candidate report CF hash differs from trusted private source.": (
            "candidate-cf-hash-mismatch"
        ),
        "Private realistic benchmark must score 5..10 tasks.": (
            "candidate-task-count-invalid"
        ),
        "Candidate realistic benchmark terminated unexpectedly.": (
            "candidate-unexpected-exit"
        ),
        "Candidate benchmark exit code disagrees with harness_passed.": (
            "candidate-exit-report-mismatch"
        ),
        "Trusted paid-budget broker limits differ from requested limits.": (
            "broker-limit-mismatch"
        ),
        "Candidate paid-budget report differs from trusted limits.": (
            "candidate-budget-limit-mismatch"
        ),
        "Candidate model dispatch count differs from trusted transport count.": (
            "candidate-dispatch-count-mismatch"
        ),
        "Trusted paid-budget broker exceeded a hard limit.": (
            "broker-hard-limit-exceeded"
        ),
        "Candidate follow-up task id is unsafe.": "candidate-follow-up-id-invalid",
        "Candidate follow-up category is unsupported.": (
            "candidate-follow-up-category-invalid"
        ),
        "Candidate follow-up list exceeds the task bound.": (
            "candidate-follow-up-count-invalid"
        ),
    }


def test_unknown_failures_collapse_without_emitting_exception_text() -> None:
    function = _section(
        _runner_text(),
        "function Write-SanitizedFailureDiagnostic",
        "\n}\n\nif ($ProductCommit",
    )

    assert '$code = "trusted-validation-failure"' in function
    assert "$FailureDiagnosticCodes.ContainsKey($message)" in function
    assert '$code = [string]$FailureDiagnosticCodes[$message]' in function
    assert 'Write-Host "Paid benchmark diagnostic: code=$code"' in function
    host_lines = [line for line in function.splitlines() if "Write-Host" in line]
    assert host_lines
    assert all("$message" not in line for line in host_lines)
    assert all("$Failure" not in line for line in host_lines)
    assert "Get-Content" not in function
    assert "Get-Item" not in function


def test_broker_stop_reason_and_usage_are_bounded_before_output() -> None:
    text = _runner_text()
    allowed = _section(
        text,
        "$AllowedBrokerStopReasons = @(",
        "\n)\n$FailureDiagnosticCodes",
    )
    reasons = re.findall(r'^\s*"([^"]+)"$', allowed, flags=re.MULTILINE)
    assert reasons == [
        "max-model-turns",
        "max-paid-input-tokens",
        "max-paid-output-tokens",
        "request-input-reservation-exceeds-budget",
        "provider-output-limit-exceeds-reservation",
    ]

    function = _section(
        text,
        "function Write-SanitizedFailureDiagnostic",
        "\n}\n\nif ($ProductCommit",
    )
    assert "$stopReason -notin $AllowedBrokerStopReasons" in function
    assert (
        '$stopReason = if ([string]::IsNullOrWhiteSpace($stopReason)) '
        '{ "none" } else { "other" }'
    ) in function
    assert "[int64]$ProxyState.dispatched_calls" in function
    assert "[int64]$ProxyState.prevented_calls" in function
    assert "[int64]$ProxyState.charged.input_tokens" in function
    assert "[int64]$ProxyState.charged.output_tokens" in function
    assert "Paid benchmark broker usage: unavailable" in function
    assert "OPENAI_API_KEY" not in function
    assert "DEEPSEEK_API_KEY" not in function
    assert "OPENAI_PROXY_URL" not in function
