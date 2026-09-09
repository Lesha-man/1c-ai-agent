from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMMAND_WORKFLOW = ROOT / ".github" / "workflows" / "realistic-paid-command.yml"
PAID_WORKFLOW = ROOT / ".github" / "workflows" / "realistic-benchmark.yml"
ENABLED_CONTRACT = ROOT / "tests" / "realistic" / "data" / "realistic-benchmark-enabled.yml"
SMOKE_WORKFLOW = ROOT / ".github" / "workflows" / "onec-smoke.yml"


def test_paid_action_entrypoints_are_absent_until_owner_reenables_them() -> None:
    assert not COMMAND_WORKFLOW.exists()
    assert not PAID_WORKFLOW.exists()


def test_enabled_paid_contract_is_inert_test_data_only() -> None:
    text = ENABLED_CONTRACT.read_text(encoding="utf-8")

    assert "name: Realistic 1C Paid Benchmark" in text
    assert "workflow_dispatch:" in text
    assert "environment: live-benchmark" in text
    assert "run-private-realistic-paid.ps1" in text
    assert ".github/workflows" not in ENABLED_CONTRACT.as_posix()


def test_onec_smoke_has_no_paid_realistic_model_path() -> None:
    text = SMOKE_WORKFLOW.read_text(encoding="utf-8")

    assert "run_realistic_luna_canary" not in text
    assert "realistic-paid-command.yml" not in text
    assert "uses: ./.github/workflows/realistic-benchmark.yml" not in text
