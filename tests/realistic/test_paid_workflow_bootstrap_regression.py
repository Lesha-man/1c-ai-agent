from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / "tests" / "realistic" / "data" / "realistic-benchmark-enabled.yml"


def test_trusted_runtime_bootstrap_avoids_powershell_python_c_quote_rewriting() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    runtime = text[
        text.index("- name: Prepare trusted run-owned Product Alpha runtime") : text.index(
            "- name: Prepare sole realistic source from owner CF"
        )
    ]

    assert "python -c @'" not in runtime
    assert "$bootstrap = @'" in runtime
    assert "$bootstrap | python -S -" in runtime
    assert 'raise SystemExit(f"trusted dependency bootstrap imported candidate {label}")' in runtime
    assert runtime.index("PRIVATE_REALISTIC_RUNTIME_ROOT=$runtimeRoot") < runtime.index(
        "$bootstrap | python -S -"
    )


def test_summary_step_tolerates_failure_before_evidence_initialization() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    summary = text[
        text.index("- name: Publish sanitized realistic summary") : text.index(
            "- name: Remove local preparation manifest"
        )
    ]

    guard = "[string]::IsNullOrWhiteSpace($env:PRIVATE_REALISTIC_EVIDENCE)"
    assert guard in summary
    assert summary.index(guard) < summary.index(
        '$summary = Join-Path $env:PRIVATE_REALISTIC_EVIDENCE "trusted-realistic-summary.json"'
    )
    assert '"Trusted private realistic summary was not produced."' in summary
