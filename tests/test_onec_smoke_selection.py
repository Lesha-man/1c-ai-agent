from __future__ import annotations

from pathlib import Path

import pytest

from scripts.ci.onec_smoke_selection import (
    WORKFLOW_POLICY_NODE_IDS,
    OneCSmokeSelection,
    _read_changed_files,
    select_onec_smoke_profile,
)


def _select(*paths: str, event: str = "pull_request") -> OneCSmokeSelection:
    return select_onec_smoke_profile(event, tuple(paths))


def test_realistic_workflow_only_change_uses_bounded_real_onec_profile() -> None:
    selection = _select(
        ".github/workflows/realistic-benchmark.yml",
        "tests/realistic/test_local_runner_policy.py",
        "docs/REALISTIC_BENCHMARK.md",
    )

    assert selection.profile == "workflow-policy"
    assert selection.node_ids == WORKFLOW_POLICY_NODE_IDS
    assert selection.measure_workflow_profile is False


def test_realistic_preflight_policy_change_uses_same_bounded_profile() -> None:
    selection = _select(
        ".github/workflows/realistic-preflight.yml",
        "tests/realistic/test_private_cf_workflow_policy.py",
    )

    assert selection.profile == "workflow-policy"
    assert selection.node_ids == WORKFLOW_POLICY_NODE_IDS


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/onec-smoke.yml",
        "scripts/ci/onec_smoke_selection.py",
        "tests/test_onec_smoke_selection.py",
        "scripts/ci/smoke-onec-platform.ps1",
        "pyproject.toml",
        "integrations/enterprise/runtime.py",
        "integrations/onec_cli/adapter.py",
        "integrations/onec_mcp/adapter.py",
        "fixtures/onec/Configuration.xml",
        "tests/integration/test_enterprise_real_1c.py",
        "unknown/path.txt",
    ],
)
def test_shared_unknown_or_policy_self_changes_force_full_profile(path: str) -> None:
    selection = _select(".github/workflows/realistic-benchmark.yml", path)

    assert selection.profile == "full"
    assert selection.node_ids == ()


def test_selection_policy_changes_request_same_runner_profile_measurement() -> None:
    selection = _select("scripts/ci/onec_smoke_selection.py")

    assert selection.profile == "full"
    assert selection.measure_workflow_profile is True
    assert selection.workflow_policy_node_ids == WORKFLOW_POLICY_NODE_IDS


@pytest.mark.parametrize("event", ["push", "workflow_dispatch", "schedule", ""])
def test_non_pull_request_events_always_run_full(event: str) -> None:
    selection = _select(".github/workflows/realistic-benchmark.yml", event=event)

    assert selection.profile == "full"
    assert selection.node_ids == ()


def test_empty_pull_request_change_set_fails_closed_to_full() -> None:
    selection = _select()

    assert selection.profile == "full"
    assert selection.node_ids == ()


@pytest.mark.parametrize(
    "path",
    [
        "../escape",
        "/absolute",
        r"tests\integration\test.py",
        "a//b",
        " docs/REALISTIC_BENCHMARK.md",
        "docs/REALISTIC_BENCHMARK.md ",
    ],
)
def test_malformed_repository_paths_are_rejected(path: str) -> None:
    with pytest.raises(ValueError):
        _select(path)


def test_workflow_collects_both_sides_of_renamed_paths() -> None:
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "onec-smoke.yml"
    ).read_text(encoding="utf-8")

    assert "paths.push(String(file.filename));" in workflow
    assert "if (file.previous_filename)" in workflow
    assert "paths.push(String(file.previous_filename));" in workflow


def test_changed_file_reader_accepts_powershell_utf8_bom(tmp_path: Path) -> None:
    changed = tmp_path / "changed-files.json"
    changed.write_bytes(b'\xef\xbb\xbf[".github/workflows/realistic-preflight.yml"]\r\n')

    assert _read_changed_files(changed) == (".github/workflows/realistic-preflight.yml",)


def test_workflow_profile_keeps_real_fixture_and_private_cleanup_oracles() -> None:
    assert WORKFLOW_POLICY_NODE_IDS == (
        "tests/integration/test_onec_fixture.py::test_onec_fixture_round_trip",
        "tests/realistic/test_private_cf_createinfobase_regression.py::test_private_cf_summary_persistence_failure_executes_owned_cleanup",
    )
