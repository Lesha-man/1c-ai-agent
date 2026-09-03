from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.run_realistic_native_dump_probe import (
    _private_cf_revision,
    _safe_dump_classification,
)

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-luna-canary.yml"
SCRIPT = ROOT / "scripts" / "run_realistic_native_dump_probe.py"


def _diagnostic(code: str, message: str, raw_excerpt: str = "") -> SimpleNamespace:
    return SimpleNamespace(code=code, message=message, raw_excerpt=raw_excerpt)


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


def test_native_dump_probe_runs_before_paid_broker_and_never_runs_session() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    script = SCRIPT.read_text(encoding="utf-8")

    assert "Run native dump probe before model use" in workflow
    assert "run_realistic_native_dump_probe.py" in workflow
    assert workflow.index("Run native dump probe before model use") < workflow.index(
        "Checkout trusted broker policy"
    )
    assert workflow.index("Run native dump probe before model use") < workflow.index(
        "Run one real localized code task with Luna"
    )
    assert "session.run(" not in script
    assert "unused-native-dump-probe-key" in script
    assert "rollback_task" in script
    assert '_mark_stage("dump-objects")' in script
    assert '_mark_stage("source-search-prebuild")' in script
    assert "warm_realistic_source_search" in script
    assert "stage={_CURRENT_STAGE}" in script
