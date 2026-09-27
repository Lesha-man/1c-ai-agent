from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.run_realistic_native_dump_probe import (
    _private_cf_revision,
    _safe_disposable_failure_signature,
    _safe_dump_classification,
    _safe_enterprise_classification,
)

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-luna-canary.yml"
SCRIPT = ROOT / "scripts" / "run_realistic_native_dump_probe.py"
ENTERPRISE_PREPARE = ROOT / "scripts" / "ci" / "prepare-enterprise-web-test-uncached.ps1"
ENTERPRISE_LIFECYCLE = ROOT / "integrations" / "enterprise" / "_cc1c_lifecycle.py"


def _diagnostic(code: str, message: str, raw_excerpt: str = "") -> SimpleNamespace:
    return SimpleNamespace(code=code, message=message, raw_excerpt=raw_excerpt)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            "fresh disposable 1C baseline failed authoritative CheckConfig",
            "clone-baseline-check-failed",
        ),
        (
            "1C bootstrap phase disable-support failed (process=1, native=1)",
            "clone-bootstrap-failed",
        ),
        (
            "pre-existing extension 'PrivateName' failed authoritative load",
            "clone-preexisting-extension",
        ),
    ],
)
def test_native_dump_probe_sanitizes_disposable_clone_failures(
    message: str,
    expected: str,
) -> None:
    assert _safe_disposable_failure_signature(RuntimeError(message)) == expected


def test_native_dump_probe_cleanup_does_not_overwrite_failure_stage() -> None:
    script = SCRIPT.read_text(encoding="utf-8")

    assert '_mark_stage("cleanup")' not in script
    assert "phase=cleanup state=started" in script
    assert "failure_signature={_safe_disposable_failure_signature(exc)}" in script


def test_private_cf_revision_is_content_addressed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cf = tmp_path / "owner.cf"
    content = b"trusted-owner-cf"
    cf.write_bytes(content)
    monkeypatch.setenv("PRIVATE_CF_PATH", str(cf))

    assert _private_cf_revision() == hashlib.sha256(content).hexdigest()


def test_native_dump_probe_classifies_adapter_no_source_files() -> None:
    result = SimpleNamespace(
        diagnostics=(
            _diagnostic("mcp.protocol", "successful dump_objects returned no source files"),
        ),
        failure=SimpleNamespace(message="MCP mutation outcome is unknown"),
    )

    classification = _safe_dump_classification(result)

    assert classification.mcp_code == "mcp.protocol"
    assert classification.adapter_protocol == "no_source_files"
    assert classification.native_step == "none"
    assert not classification.missing_forms


def test_native_dump_probe_recognizes_typed_native_failure_code() -> None:
    result = SimpleNamespace(
        diagnostics=(
            _diagnostic("mcp.native.forms-incomplete", "native MCP operation reported failure"),
        ),
        failure=SimpleNamespace(message="MCP mutation outcome is unknown"),
    )

    classification = _safe_dump_classification(result)

    assert classification.mcp_code == "mcp.native.forms-incomplete"
    assert classification.native_step == "fix_forms_incomplete"
    assert classification.adapter_protocol == "none"


def test_native_dump_probe_exposes_only_allowlisted_native_shape() -> None:
    secret = "SENSITIVE-CATALOG-AND-PATH"
    result = SimpleNamespace(
        diagnostics=(
            _diagnostic("mcp.protocol", "pinned MCP protocol response was invalid"),
            _diagnostic(
                "onec_mcp.safety_signal",
                "sanitized native reconciliation signal",
                (
                    "native MCP operation reported failure; step=fix_forms_incomplete; "
                    f"missingForms=['{secret}']"
                ),
            ),
        ),
        failure=SimpleNamespace(message="MCP mutation outcome is unknown"),
    )

    classification = _safe_dump_classification(result)

    assert classification.mcp_code == "mcp.protocol"
    assert classification.native_step == "fix_forms_incomplete"
    assert classification.missing_forms
    assert secret not in repr(classification)


def test_native_dump_probe_collapses_unknown_native_steps() -> None:
    secret_step = "privateSecretValue"
    result = SimpleNamespace(
        diagnostics=(
            _diagnostic(
                "onec_mcp.safety_signal",
                "sanitized native reconciliation signal",
                f"native MCP operation reported failure; step={secret_step}",
            ),
        ),
        failure=None,
    )

    classification = _safe_dump_classification(result)

    assert classification.native_step == "other"
    assert secret_step not in repr(classification)


def test_enterprise_pre_model_probe_classifies_server_2016_browser_dependency_safely() -> None:
    secret = "C:/private/browser/path"
    result = SimpleNamespace(
        diagnostics=(
            _diagnostic(
                "enterprise.process-output",
                "Enterprise web client/browser connection failed",
                (
                    "chrome.exe cannot start because api-ms-win-core-apiquery-l2-1-0.dll "
                    f"is missing at {secret}"
                ),
            ),
        ),
        failure=SimpleNamespace(message="Enterprise web client/browser connection failed"),
    )

    classification = _safe_enterprise_classification(result)

    assert classification.failure_signature == "windows-apiquery-dll"
    assert classification.diagnostic_present
    assert secret not in repr(classification)


def test_enterprise_pre_model_probe_hashes_unknown_browser_output_without_echoing_it() -> None:
    secret = "PRIVATE-BROWSER-FAILURE-TEXT"
    result = SimpleNamespace(
        diagnostics=(_diagnostic("enterprise.process-output", "browser failed", secret),),
        failure=None,
    )

    classification = _safe_enterprise_classification(result)

    assert classification.failure_signature.startswith("other-")
    assert secret not in repr(classification)


def test_enterprise_bootstrap_pins_server_2016_compatible_playwright() -> None:
    script = ENTERPRISE_PREPARE.read_text(encoding="utf-8")

    assert '$PlaywrightVersion = "1.56.1"' in script
    assert (
        "sha512-aFi5B0WovBHTEvpM3DzXTUaeN6eN0qWnTkKx4NQaH4Wvcmc153PdaY2UBdSYKaGYw+UyWXSVyxDUg5DoPEttjw=="
        in script
    )
    assert (
        "sha512-hutraynyn31F+Bifme+Ps9Vq59hKuUCz7H1kDOcBs+2oGguKkWTU50bBWrtz34OUWmIwpBTWDxaRPXrIXkgvmQ=="
        in script
    )
    assert 'playwright.get("version") != "1.58.2"' in script
    assert 'core.get("version") != "1.58.2"' in script
    assert "Set-PinnedPlaywrightRuntime -WebTestRoot $webTestRoot" in script
    assert "playwright_lock = $PlaywrightVersion" in script
    assert "playwright@latest" not in script

    install = script.index("& $nodeExe $playwrightCli install chromium")
    restore = script.index("# Dependency installation is allowed to differ in node_modules")
    assert install < restore
    assert 'Join-Path $webTestSource "package.json"' in script[restore:]
    assert 'Join-Path $webTestSource "package-lock.json"' in script[restore:]
    assert 'Join-Path $webTestRoot "package.json"' in script[restore:]
    assert 'Join-Path $webTestRoot "package-lock.json"' in script[restore:]


def test_enterprise_cleanup_retries_only_the_exact_owned_apache_path() -> None:
    lifecycle = ENTERPRISE_LIFECYCLE.read_text(encoding="utf-8")

    assert 'cleanup_env["ONEC_AI_OWNED_HTTPD"] = str(httpd)' in lifecycle
    assert "[System.IO.Path]::GetFullPath($_.Path) -ieq $target" in lifecycle
    assert "stop_deadline = perf_counter() + 10.0" in lifecycle
    assert "if outcome.exit_code != 2:" in lifecycle
    assert "apache-stop-timeout" in lifecycle


def test_native_dump_probe_remains_unpaid_inside_restored_luna_gate() -> None:
    script = SCRIPT.read_text(encoding="utf-8")

    assert WORKFLOW.exists()
    assert "session.run(" not in script
    assert "unused-native-dump-probe-key" in script
    assert "rollback_task" in script
    assert '_mark_stage("dump-objects")' in script
    assert '_mark_stage("enterprise-runtime-preparation")' in script
    assert '_mark_stage("enterprise-web-client")' in script
    assert "enterprise.run_test(CODE_ONLY_SMOKE_SCENARIO_ID, controls)" in script
    assert "and enterprise_result.succeeded" in script
    assert "shared._export_luna_enterprise_bootstrap(" in script
    assert "state=exported-before-paid-model" in script
    assert "bootstrap_cache_error is None" in script
    assert '_mark_stage("source-search-prebuild")' in script
    assert "warm_realistic_source_search" in script
    assert "stage={_CURRENT_STAGE}" in script
