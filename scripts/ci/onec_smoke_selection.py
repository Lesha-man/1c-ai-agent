from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_FULL_PROFILE = "full"
_TARGETED_PROFILE = "targeted"
_PLATFORM_ONLY_PROFILE = "platform-only"
_POLICY_ONLY_PROFILE = "policy-only"

WORKFLOW_POLICY_NODE_IDS: tuple[str, ...] = ()

_ENTERPRISE_CANARY = (
    "tests/integration/test_enterprise_real_1c.py::test_enterprise_acceptance_passes_real_fixture"
)
_FORM_CANARY = (
    "tests/integration/test_form_onec_integration.py::"
    "test_real_onec_managed_form_semantic_edit_and_enterprise_attestation"
)
_EXTENSION_FORM_CANARY = (
    "tests/integration/test_extension_form_module_onec_integration.py::"
    "test_realistic_form_module_extension_task_executes_without_mutating_base_source"
)
_EXTENSION_STATE_CANARY = (
    "tests/integration/test_infobase_extension_state_onec_integration.py::"
    "test_selected_infobase_extension_state_is_read_through_official_com_api"
)
_INFOBASE_INTAKE_CANARY = (
    "tests/integration/test_infobase_intake_onec_integration.py::"
    "test_selected_file_infobase_capture_builds_separate_attested_test"
)
_INFOBASE_DELIVERY_CANARY = (
    "tests/integration/test_infobase_delivery_onec_integration.py::"
    "test_verified_candidate_applies_back_to_same_selected_file_infobase"
)
_LOCAL_RUNTIME_CANARY = (
    "tests/integration/test_local_runtime_onec_integration.py::"
    "test_local_runtime_semantic_composition_routes_real_fixture_and_cleans"
)
_PAID_COPY_CANARY = "tests/integration/test_paid_copy_optimizations.py"

_WORKFLOW_POLICY_PATHS = frozenset(
    {
        ".github/workflows/realistic-benchmark.yml",
        ".github/workflows/realistic-preflight.yml",
        "docs/REALISTIC_BENCHMARK.md",
        "tests/realistic/test_local_runner_policy.py",
        "tests/realistic/test_paid_workflow_bootstrap_regression.py",
        "tests/realistic/test_private_cf_workflow_policy.py",
        "tests/realistic/test_private_effective_workflow_policy.py",
        "tests/realistic/test_private_realistic_workflow_policy.py",
        "tests/realistic/test_paid_failure_diagnostics_policy.py",
        "tests/realistic/test_paid_timeout_and_raw_log_contract.py",
        "tests/realistic/test_paid_source_shape_fingerprint.py",
        "tests/realistic/test_private_cf_cache_policy.py",
    }
)
_WORKFLOW_ENTRYPOINTS = frozenset(
    {
        ".github/workflows/realistic-benchmark.yml",
        ".github/workflows/realistic-preflight.yml",
    }
)

_PLATFORM_ONLY_PATHS = frozenset(
    {
        ".github/workflows/onec-smoke.yml",
        "scripts/ci/onec_smoke_selection.py",
        "tests/test_onec_smoke_selection.py",
        "tests/test_disposable_onec.py",
        "tests/test_disposable_onec_baseline_support.py",
        "tests/test_disposable_onec_crash_consistency.py",
        "tests/test_disposable_effective_extensions.py",
        "tests/test_effective_extension_identity_reuse.py",
        "tests/test_infobase_codex_regressions.py",
        "tests/test_infobase_delivery.py",
        "tests/test_infobase_extension_state.py",
        "tests/test_infobase_intake.py",
        "tests/test_infobase_intake_path_safety.py",
        "tests/test_infobase_product_stability.py",
        "tests/test_infobase_runtime.py",
        "tests/test_onec_test_baseline.py",
        "tests/test_runtime_platform_version.py",
        "tests/realistic/test_luna_canary.py",
    }
)

_INFOBASE_SOURCE_PATHS = frozenset(
    {
        "integrations/infobase_extension_state.py",
        "integrations/infobase_intake.py",
        "integrations/infobase_runtime.py",
        "integrations/runtime_platform_version.py",
        "tests/integration/test_infobase_extension_state_onec_integration.py",
        "tests/integration/test_infobase_intake_onec_integration.py",
    }
)
_INFOBASE_DELIVERY_PATHS = frozenset(
    {
        "integrations/_infobase_delivery_service.py",
        "integrations/_infobase_delivery_state.py",
        "integrations/infobase_delivery.py",
        "tests/integration/test_infobase_delivery_onec_integration.py",
    }
)
_DISPOSABLE_SOURCE_PATHS = frozenset({"integrations/disposable_onec.py"})
_SHARED_BASELINE_PATHS = frozenset(
    {
        "tests/integration/conftest.py",
        "tests/integration/onec_baseline.py",
    }
)
_ENTERPRISE_CANARY_PATHS = frozenset({"tests/integration/test_enterprise_real_1c.py"})
_BROWSER_ACCEPTANCE_PATHS = frozenset(
    {
        "agent/_planner_context.py",
        "agent/_planner_decode.py",
        "agent/_planner_decode_items.py",
        "agent/_planner_parse.py",
        "agent/plan_codec.py",
        "agent/planned_acceptance.py",
        "docs/ENTERPRISE_ACCEPTANCE.md",
        "integrations/enterprise/__init__.py",
        "integrations/enterprise/_cc1c_evidence.py",
        "integrations/enterprise/_cc1c_execution.py",
        "integrations/enterprise/_cc1c_protocol.py",
        "integrations/enterprise/_cc1c_terminal.py",
        "integrations/enterprise/_validation.py",
        "integrations/enterprise/cc1c_web.py",
        "integrations/enterprise/scenario.py",
        "tests/integration/test_enterprise_adapter_outcomes.py",
        "tests/integration/test_enterprise_diagnostics.py",
        "tests/integration/test_enterprise_form_steps.py",
        "tests/integration/test_extension_form_module_onec_integration.py",
        "tests/integration/test_form_onec_integration.py",
        "tests/test_acceptance_contract.py",
        "tests/test_acceptance_retry_review_regressions_a.py",
        "tests/test_form_plan_intent.py",
        "tests/test_generalized_acceptance.py",
        "tests/test_planner.py",
        "tools/acceptance.py",
    }
)
_PAID_COPY_PATHS = frozenset({"tests/integration/test_paid_copy_optimizations.py"})

_FULL_PROFILE_PREFIXES = (
    "integrations/onec_cli/",
    "integrations/onec_mcp/",
    "fixtures/onec/",
    "tests/golden/",
)
_FULL_PROFILE_PATHS = frozenset(
    {
        "pyproject.toml",
        "scripts/ci/smoke-onec-platform.ps1",
        "scripts/ci/prepare-enterprise-web-test.ps1",
        "scripts/ci/prepare-enterprise-web-test-uncached.ps1",
        "scripts/ci/enterprise_runtime_cache.py",
        "scripts/ci/pinned_https_download.py",
        "scripts/run-product-alpha-benchmark.py",
        "docs/ONEC_FIXTURE.md",
    }
)


@dataclass(frozen=True, slots=True)
class OneCSmokeSelection:
    profile: str
    node_ids: tuple[str, ...]
    measure_workflow_profile: bool
    workflow_policy_node_ids: tuple[str, ...] = WORKFLOW_POLICY_NODE_IDS


def select_onec_smoke_profile(
    event_name: str,
    changed_files: tuple[str, ...],
) -> OneCSmokeSelection:
    event = event_name.strip()
    files = _normalize_paths(changed_files)

    if event != "pull_request" or not files:
        return OneCSmokeSelection(_FULL_PROFILE, (), False)

    if files.issubset(_WORKFLOW_POLICY_PATHS) and bool(files & _WORKFLOW_ENTRYPOINTS):
        return OneCSmokeSelection(_POLICY_ONLY_PROFILE, (), False)

    if _requires_full_profile(files):
        return OneCSmokeSelection(_FULL_PROFILE, (), False)

    nodes: set[str] = set()
    recognized: set[str] = set(_PLATFORM_ONLY_PATHS)
    recognized.update(_WORKFLOW_POLICY_PATHS)
    recognized.update(path for path in files if _is_python_test_only_path(path))

    if files & _INFOBASE_SOURCE_PATHS:
        nodes.update((_EXTENSION_STATE_CANARY, _INFOBASE_INTAKE_CANARY))
        recognized.update(_INFOBASE_SOURCE_PATHS)
    if files & _INFOBASE_DELIVERY_PATHS:
        nodes.update((_INFOBASE_DELIVERY_CANARY, _INFOBASE_INTAKE_CANARY))
        recognized.update(_INFOBASE_DELIVERY_PATHS)
    if files & _DISPOSABLE_SOURCE_PATHS:
        nodes.add(_LOCAL_RUNTIME_CANARY)
        recognized.update(_DISPOSABLE_SOURCE_PATHS)
    if files & _SHARED_BASELINE_PATHS:
        nodes.update(
            (
                _ENTERPRISE_CANARY,
                _EXTENSION_STATE_CANARY,
                _INFOBASE_DELIVERY_CANARY,
                _INFOBASE_INTAKE_CANARY,
                _LOCAL_RUNTIME_CANARY,
            )
        )
        recognized.update(_SHARED_BASELINE_PATHS)
    if files & _ENTERPRISE_CANARY_PATHS:
        nodes.add(_ENTERPRISE_CANARY)
        recognized.update(_ENTERPRISE_CANARY_PATHS)
    if files & _BROWSER_ACCEPTANCE_PATHS:
        nodes.update((_ENTERPRISE_CANARY, _FORM_CANARY, _EXTENSION_FORM_CANARY))
        recognized.update(_BROWSER_ACCEPTANCE_PATHS)
    if files & _PAID_COPY_PATHS:
        nodes.add(_PAID_COPY_CANARY)
        recognized.update(_PAID_COPY_PATHS)

    if not files.issubset(recognized):
        return OneCSmokeSelection(_FULL_PROFILE, (), False)

    if nodes:
        return OneCSmokeSelection(_TARGETED_PROFILE, tuple(sorted(nodes)), False)
    return OneCSmokeSelection(_PLATFORM_ONLY_PROFILE, (), False)


def _is_python_test_only_path(path: str) -> bool:
    return (
        path.startswith("tests/")
        and path.endswith(".py")
        and path.removeprefix("tests/").count("/") == 0
    )


def _requires_full_profile(files: frozenset[str]) -> bool:
    if files & _FULL_PROFILE_PATHS:
        return True
    return any(path.startswith(prefix) for path in files for prefix in _FULL_PROFILE_PREFIXES)


def _normalize_paths(paths: tuple[str, ...]) -> frozenset[str]:
    result: set[str] = set()
    for raw in paths:
        if not isinstance(raw, str):
            raise TypeError("changed-file entries must be strings")
        path = raw.strip()
        if (
            path != raw
            or not path
            or path.startswith("/")
            or "\\" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))
        ):
            raise ValueError("changed-file path is not a normalized repository path")
        result.add(path)
    return frozenset(result)


def _read_changed_files(path: Path) -> tuple[str, ...]:
    payload: Any = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, list) or any(not isinstance(item, str) for item in payload):
        raise ValueError("changed-files JSON must be an array of strings")
    return tuple(payload)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Resolve the repository-owned real-1C smoke profile."
    )
    parser.add_argument("--event", required=True)
    parser.add_argument("--changed-files-json", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    return parser


def main() -> int:
    args = _parser().parse_args()
    selection = select_onec_smoke_profile(
        args.event,
        _read_changed_files(args.changed_files_json),
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(asdict(selection), ensure_ascii=True, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
