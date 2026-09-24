from __future__ import annotations

from pathlib import Path

import pytest

from scripts.ci.onec_smoke_selection import (
    WORKFLOW_POLICY_NODE_IDS,
    OneCSmokeSelection,
    _read_changed_files,
    select_onec_smoke_profile,
)

_ENTERPRISE = (
    "tests/integration/test_enterprise_real_1c.py::test_enterprise_acceptance_passes_real_fixture"
)
_FORM = (
    "tests/integration/test_form_onec_integration.py::"
    "test_real_onec_managed_form_semantic_edit_and_enterprise_attestation"
)
_EXTENSION_FORM = (
    "tests/integration/test_extension_form_module_onec_integration.py::"
    "test_extension_form_structural_edits_fail_then_repair_in_real_onec"
)
_EXTENSION_STATE = (
    "tests/integration/test_infobase_extension_state_onec_integration.py::"
    "test_selected_infobase_extension_state_is_read_through_official_com_api"
)
_INFOBASE_INTAKE = (
    "tests/integration/test_infobase_intake_onec_integration.py::"
    "test_selected_file_infobase_capture_builds_separate_attested_test"
)
_INFOBASE_DELIVERY = (
    "tests/integration/test_infobase_delivery_onec_integration.py::"
    "test_verified_candidate_applies_back_to_same_selected_file_infobase"
)
_LOCAL_RUNTIME = (
    "tests/integration/test_local_runtime_onec_integration.py::"
    "test_local_runtime_semantic_composition_routes_real_fixture_and_cleans"
)
_PAID_COPY = "tests/integration/test_paid_copy_optimizations.py"


def _select(*paths: str, event: str = "pull_request") -> OneCSmokeSelection:
    return select_onec_smoke_profile(event, tuple(paths))


def test_realistic_workflow_only_change_skips_real_onec_profile() -> None:
    selection = _select(
        ".github/workflows/realistic-benchmark.yml",
        "tests/realistic/test_local_runner_policy.py",
        "docs/REALISTIC_BENCHMARK.md",
    )

    assert selection.profile == "policy-only"
    assert selection.node_ids == ()
    assert selection.measure_workflow_profile is False


def test_realistic_luna_canary_policy_change_uses_same_policy_only_profile() -> None:
    selection = _select(".github/workflows/realistic-luna-canary.yml")

    assert selection.profile == "policy-only"
    assert selection.node_ids == ()


def test_realistic_preflight_policy_change_uses_same_policy_only_profile() -> None:
    selection = _select(
        ".github/workflows/realistic-preflight.yml",
        "tests/realistic/test_private_cf_workflow_policy.py",
    )

    assert selection.profile == "policy-only"
    assert selection.node_ids == ()


def test_infobase_product_changes_target_only_infobase_real_onec_canaries() -> None:
    selection = _select(
        "integrations/infobase_intake.py",
        "integrations/infobase_extension_state.py",
        "tests/test_infobase_intake.py",
    )

    assert selection.profile == "targeted"
    assert selection.node_ids == tuple(sorted((_EXTENSION_STATE, _INFOBASE_INTAKE)))


def test_delivery_product_changes_target_delivery_and_intake_canaries() -> None:
    selection = _select(
        "integrations/infobase_delivery.py",
        "integrations/_infobase_delivery_service.py",
        "integrations/_infobase_delivery_state.py",
        "tests/test_infobase_delivery.py",
    )

    assert selection.profile == "targeted"
    assert selection.node_ids == tuple(sorted((_INFOBASE_DELIVERY, _INFOBASE_INTAKE)))


def test_disposable_environment_change_targets_local_runtime_canary() -> None:
    selection = _select("integrations/disposable_onec.py")

    assert selection.profile == "targeted"
    assert selection.node_ids == (_LOCAL_RUNTIME,)


def test_shared_baseline_change_targets_small_cross_surface_canary_set() -> None:
    selection = _select("tests/integration/onec_baseline.py")

    assert selection.profile == "targeted"
    assert selection.node_ids == tuple(
        sorted(
            (
                _ENTERPRISE,
                _EXTENSION_STATE,
                _INFOBASE_DELIVERY,
                _INFOBASE_INTAKE,
                _LOCAL_RUNTIME,
            )
        )
    )


def test_current_infobase_pr_surface_excludes_unrelated_heavy_browser_tests() -> None:
    selection = _select(
        "integrations/disposable_onec.py",
        "integrations/infobase_extension_state.py",
        "integrations/infobase_intake.py",
        "integrations/infobase_runtime.py",
        "integrations/runtime_platform_version.py",
        "tests/integration/conftest.py",
        "tests/integration/onec_baseline.py",
        "tests/integration/test_enterprise_real_1c.py",
        "tests/integration/test_infobase_extension_state_onec_integration.py",
        "tests/integration/test_infobase_intake_onec_integration.py",
        "tests/integration/test_paid_copy_optimizations.py",
        "tests/test_infobase_runtime.py",
    )

    assert selection.profile == "targeted"
    assert selection.node_ids == tuple(
        sorted(
            (
                _ENTERPRISE,
                _EXTENSION_STATE,
                _INFOBASE_DELIVERY,
                _INFOBASE_INTAKE,
                _LOCAL_RUNTIME,
                _PAID_COPY,
            )
        )
    )
    assert not any("test_form_onec_integration.py" in node for node in selection.node_ids)
    assert not any(
        "test_extension_form_module_onec_integration.py" in node for node in selection.node_ids
    )


def test_policy_or_unit_only_pr_uses_platform_only_smoke() -> None:
    for path in (
        ".github/workflows/onec-smoke.yml",
        "scripts/ci/onec_smoke_selection.py",
        "tests/test_onec_smoke_selection.py",
        "tests/test_infobase_codex_regressions.py",
        "tests/test_infobase_delivery.py",
        "tests/realistic/test_luna_canary.py",
    ):
        selection = _select(path)

        assert selection.profile == "platform-only", path
        assert selection.node_ids == (), path


def test_shared_unknown_or_high_risk_changes_force_full_profile() -> None:
    for path in (
        "pyproject.toml",
        "scripts/ci/smoke-onec-platform.ps1",
        "scripts/ci/prepare-enterprise-web-test.ps1",
        "integrations/enterprise/runtime.py",
        "integrations/onec_cli/adapter.py",
        "integrations/onec_mcp/adapter.py",
        "fixtures/onec/Configuration.xml",
        "tests/integration/test_executor_onec_integration.py",
        "tests/executor_test_support.py",
        "tests/test_form_executor.py",
        "tests/test_onec_cli_process_regressions.py",
        "tests/test_workspace_blob_reuse.py",
        "tests/realistic/private_tasks.py",
        "unknown/path.txt",
    ):
        selection = _select(path)

        assert selection.profile == "full", path
        assert selection.node_ids == (), path


def test_browser_acceptance_surface_targets_only_browser_real_onec_canaries() -> None:
    selection = _select(
        "agent/_planner_parse.py",
        "agent/planned_acceptance.py",
        "tools/acceptance.py",
        "integrations/enterprise/_cc1c_protocol.py",
        "integrations/enterprise/_cc1c_evidence.py",
        "tests/integration/test_form_onec_integration.py",
        "tests/integration/test_extension_form_module_onec_integration.py",
        "tests/test_planner.py",
        "docs/ENTERPRISE_ACCEPTANCE.md",
    )

    assert selection.profile == "targeted"
    assert selection.node_ids == tuple(sorted((_ENTERPRISE, _FORM, _EXTENSION_FORM)))
    assert not any("test_infobase_delivery" in node for node in selection.node_ids)
    assert not any("test_extension_metadata" in node for node in selection.node_ids)


def test_unknown_enterprise_surface_still_fails_closed_to_full() -> None:
    selection = _select(
        "integrations/enterprise/_cc1c_protocol.py",
        "integrations/enterprise/runtime.py",
    )

    assert selection.profile == "full"
    assert selection.node_ids == ()


def test_selection_policy_with_infobase_change_still_targets_known_surface() -> None:
    selection = _select(
        "scripts/ci/onec_smoke_selection.py",
        "integrations/infobase_intake.py",
    )

    assert selection.profile == "targeted"
    assert selection.node_ids == tuple(sorted((_EXTENSION_STATE, _INFOBASE_INTAKE)))
    assert selection.measure_workflow_profile is False
    assert selection.workflow_policy_node_ids == WORKFLOW_POLICY_NODE_IDS


def test_non_pull_request_events_always_run_full() -> None:
    for event in ("push", "workflow_dispatch", "schedule", ""):
        selection = _select("integrations/infobase_intake.py", event=event)

        assert selection.profile == "full", event
        assert selection.node_ids == (), event


def test_empty_pull_request_change_set_fails_closed_to_full() -> None:
    selection = _select()

    assert selection.profile == "full"
    assert selection.node_ids == ()


def test_malformed_repository_paths_are_rejected() -> None:
    for path in (
        "../escape",
        "/absolute",
        r"tests\integration\test.py",
        "a//b",
        " docs/REALISTIC_BENCHMARK.md",
        "docs/REALISTIC_BENCHMARK.md ",
    ):
        with pytest.raises(ValueError, match="normalized repository path"):
            _select(path)


def test_onec_workflow_cancels_only_stale_same_pr_runs_and_serializes_real_onec_jobs() -> None:
    root = Path(__file__).resolve().parents[1]
    smoke = (root / ".github" / "workflows" / "onec-smoke.yml").read_text(encoding="utf-8")
    luna = (root / ".github" / "workflows" / "realistic-luna-canary.yml").read_text(
        encoding="utf-8"
    )

    assert (
        "group: onec-smoke-${{ github.repository }}-"
        "${{ github.event.pull_request.number || github.ref }}"
    ) in smoke
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in smoke
    assert "group: onec-runner-${{ github.repository }}" in smoke
    assert "cancel-in-progress: false" in smoke
    assert "group: onec-runner-${{ github.repository }}" in luna
    assert "cancel-in-progress: false" in luna
    assert "github.event.pull_request.number == 230" not in smoke
    assert (
        smoke.count("github.event.pull_request.head.repo.full_name == github.repository") >= 2
    )
    exact_head = "${{ github.event.pull_request.head.sha || github.sha }}"
    assert f"ref: {exact_head}" in smoke
    assert f"EXPECTED_SHA: {exact_head}" in smoke
    assert "persist-credentials: false" in smoke
    assert "git rev-parse HEAD" in smoke
    assert "1C smoke checkout does not match the expected exact commit." in smoke
    assert "product_sha: ${{ github.event.pull_request.head.sha }}" in smoke


def test_changed_file_reader_accepts_powershell_utf8_bom(tmp_path: Path) -> None:
    changed = tmp_path / "changed-files.json"
    changed.write_bytes(b'\xef\xbb\xbf[".github/workflows/realistic-preflight.yml"]\r\n')

    assert _read_changed_files(changed) == (".github/workflows/realistic-preflight.yml",)


def test_policy_only_profile_has_no_real_onec_nodes() -> None:
    assert WORKFLOW_POLICY_NODE_IDS == ()
