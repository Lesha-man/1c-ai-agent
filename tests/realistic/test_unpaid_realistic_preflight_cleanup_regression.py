from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-preflight.yml"


def _workflow() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _step(text: str, start: str, end: str) -> str:
    start_at = text.index(start)
    end_at = text.index(end, start_at)
    return text[start_at:end_at]


def test_preflight_registers_owned_roots_before_materialization() -> None:
    text = _workflow()
    runtime = _step(
        text,
        "- name: Prepare trusted run-owned Product Alpha runtime",
        "- name: Reconfirm exact current PR head before private source access",
    )
    assert (
        runtime.index("if (Test-Path -LiteralPath $runtimeRoot)")
        < runtime.index('"PRIVATE_REALISTIC_RUNTIME_ROOT=$runtimeRoot"')
        < runtime.index("New-Item -ItemType Directory -Path $path")
    )

    source = _step(
        text,
        "- name: Prepare sole realistic source from owner CF",
        "- name: Validate prepared source integrity without paid broker",
    )
    existence = source.index("if (Test-Path -LiteralPath $prep)")
    root_registration = source.index('"PRIVATE_CF_PREP_ROOT=$prep"')
    manifest_registration = source.index('"PRIVATE_CF_PREP_MANIFEST=$manifest"')
    materialization = source.index("New-Item -ItemType Directory -Path $prep")
    private_run = source.index("$env:RUNNER_TEMP = $prep")
    smoke = source.index("smoke-private-cf-source.ps1")
    assert (
        existence
        < root_registration
        < manifest_registration
        < materialization
        < private_run
        < smoke
    )


def test_prepared_run_stays_inside_independent_preparation_cleanup_barrier() -> None:
    text = _workflow()
    validate = _step(
        text,
        "- name: Validate prepared source integrity without paid broker",
        "- name: Ensure prepared private CF run cleanup",
    )
    prepared_cleanup = _step(
        text,
        "- name: Ensure prepared private CF run cleanup",
        "- name: Remove run-owned Product Alpha runtime",
    )
    prep_cleanup = _step(
        text,
        "- name: Remove local preparation diagnostics",
        "- name: Classify sanitized preflight result",
    )

    assert "$env:RUNNER_TEMP = $env:PRIVATE_CF_PREP_ROOT" in validate
    assert "$env:RUNNER_TEMP = $env:PRIVATE_CF_PREP_ROOT" in prepared_cleanup
    assert "preparation-root cleanup remains authoritative" in prepared_cleanup
    assert "^private-realistic-preflight-prep-[0-9]+-[0-9]+$" in prep_cleanup
    assert "System.Collections.Generic.Stack[string]" in prep_cleanup
    assert "containing a reparse point" in prep_cleanup
    assert prep_cleanup.index("containing a reparse point") < prep_cleanup.index(
        "Remove-Item -LiteralPath $root -Recurse -Force"
    )


def test_runtime_cleanup_is_exact_owned_direct_child_and_reparse_safe() -> None:
    text = _workflow()
    runtime_cleanup = _step(
        text,
        "- name: Remove run-owned Product Alpha runtime",
        "- name: Remove local preparation diagnostics",
    )
    assert "[IO.Path]::GetDirectoryName($root.TrimEnd('\\'))" in runtime_cleanup
    assert "^private-realistic-preflight-runtime-[0-9]+-[0-9]+$" in runtime_cleanup
    assert "System.Collections.Generic.Stack[string]" in runtime_cleanup
    assert "containing a reparse point" in runtime_cleanup
    assert runtime_cleanup.index("containing a reparse point") < runtime_cleanup.index(
        "Remove-Item -LiteralPath $root -Recurse -Force"
    )
