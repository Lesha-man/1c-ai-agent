from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest

from agent.mutation import (
    MutationClass,
    MutationUpdateDecision,
    enforce_database_update_policy,
)
from agent.planner import PlanChangeClass
from agent.state import PlanRevision, TaskState, TaskStatus
from integrations.onec_cli import OneCCliAdapter, OneCCliSettings, resolve_onec_executable
from integrations.workspace import FilesystemWorkspace
from tools.onec import EvidenceKind as ToolEvidenceKind
from tools.onec import OneCTools, OperationControls, OperationStatus
from tools.workspace import WorkspacePath

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"
NOW = "2026-08-14T06:30:00Z"


def _require_windows_onec() -> Path:
    if os.name != "nt":
        pytest.skip("mutation-policy integration requires the configured Windows 1C runner")
    executable, reason = resolve_onec_executable(environ=os.environ)
    if executable is None:
        pytest.skip(reason or "1C platform is not configured")
    return executable


def _read_native_result(path: Path) -> str:
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16").strip()
    return data.decode("utf-8-sig").strip()


def _run_setup_phase(
    executable: Path,
    arguments: list[str],
    diagnostics: Path,
    phase: str,
) -> None:
    log_path = diagnostics / f"{phase}.log"
    result_path = diagnostics / f"{phase}.result"
    completed = subprocess.run(
        [
            str(executable),
            *arguments,
            "/Out",
            str(log_path),
            "/DumpResult",
            str(result_path),
            "/DisableStartupDialogs",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )
    native = _read_native_result(result_path) if result_path.is_file() else "<missing>"
    if completed.returncode != 0 or native != "0":
        tail = ""
        if log_path.is_file():
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-8000:]
        pytest.fail(
            f"{phase} failed: process={completed.returncode}; native={native}\n"
            f"stdout:\n{completed.stdout[-4000:]}\n"
            f"stderr:\n{completed.stderr[-4000:]}\n"
            f"/Out tail:\n{tail}"
        )


def _attempt_state() -> TaskState:
    state = TaskState.create(
        task_id="task-26-real",
        goal="Apply a controlled structural configuration change",
        created_at=NOW,
    )
    state = state.transition(TaskStatus.PLANNING, updated_at=NOW)
    state = state.add_plan_revision(
        PlanRevision(1, "plan-26-real", NOW, "controlled structural fixture change"),
        updated_at=NOW,
    )
    state = state.transition(TaskStatus.EXECUTING, updated_at=NOW)
    return state.start_attempt(
        attempt_id="attempt-26-real",
        plan_revision=1,
        started_at=NOW,
        intended_scope=("Configuration.xml",),
    )


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_structural_actual_diff_performs_policy_controlled_update(tmp_path: Path) -> None:
    executable = _require_windows_onec()
    run_root = tmp_path / "mutation-policy-onec"
    seed_infobase = run_root / "seed"
    infobase = run_root / "structural base with spaces"
    source_root = run_root / "source"
    state_root = run_root / "workspace-state"
    run_root.mkdir()
    shutil.copytree(FIXTURE, source_root)

    configured_diagnostics = os.environ.get("CI_RESULTS_DIR")
    diagnostics_parent = (
        Path(configured_diagnostics)
        if configured_diagnostics
        else tmp_path / "mutation-policy-results"
    )
    diagnostics = diagnostics_parent / f"mutation-{uuid4().hex}"
    diagnostics.mkdir(parents=True)

    workspace = FilesystemWorkspace(source_root, state_root=state_root)
    try:
        snapshot = workspace.create_attempt_snapshot()
        config_path = WorkspacePath("Configuration.xml")
        original = workspace.read_bytes(config_path)
        updated = original.replace(b"<Version/>", b"<Version>issue26</Version>", 1)
        assert updated != original
        workspace.write_bytes(config_path, updated)
        actual_diff = workspace.diff(snapshot)
        assert [item.path.value for item in actual_diff.stats] == ["Configuration.xml"]

        _run_setup_phase(
            executable,
            ["CREATEINFOBASE", f"File={seed_infobase};"],
            diagnostics,
            "00-create-infobase",
        )
        seed_infobase.rename(infobase)
        _run_setup_phase(
            executable,
            [
                "DESIGNER",
                "/F",
                str(infobase),
                "/LoadConfigFromFiles",
                str(FIXTURE),
                "-Format",
                "Hierarchical",
            ],
            diagnostics,
            "10-load-baseline-fixture",
        )
        _run_setup_phase(
            executable,
            ["DESIGNER", "/F", str(infobase), "/UpdateDBCfg"],
            diagnostics,
            "20-establish-baseline-db-config",
        )
        _run_setup_phase(
            executable,
            [
                "DESIGNER",
                "/F",
                str(infobase),
                "/LoadConfigFromFiles",
                str(source_root),
                "-Format",
                "Hierarchical",
            ],
            diagnostics,
            "30-load-structural-change",
        )

        adapter = OneCCliAdapter(
            OneCCliSettings(
                infobase_path=infobase,
                evidence_root=diagnostics / "adapter-evidence",
                executable=executable,
                disposable_test_infobase=True,
                result_settle_seconds=2.0,
            )
        )
        controls = OperationControls(timeout_seconds=120)
        routed = await enforce_database_update_policy(
            cast(OneCTools, adapter),
            _attempt_state(),
            actual_diff,
            attempt_id="attempt-26-real",
            operation_id="attempt-26-real:update-database",
            now=NOW,
            planned_change_class=PlanChangeClass.METADATA,
            controls=controls,
        )
        assert routed.classification.mutation_class is MutationClass.METADATA_STRUCTURAL
        assert routed.decision is MutationUpdateDecision.UPDATED
        assert routed.update_called
        attempt = routed.state.current_attempt
        assert attempt is not None
        assert attempt.tool_outcomes[-1].capability.value == "update_database"
        evidence = [
            item
            for evidence_id in attempt.tool_outcomes[-1].evidence_ids
            for item in routed.state.evidence
            if item.evidence_id == evidence_id
        ]
        assert evidence
        assert all(item.artifact_ref for item in evidence)

        check = await adapter.check_configuration(controls)
        assert check.status is OperationStatus.SUCCEEDED
        assert any(item.kind is ToolEvidenceKind.NATIVE_RESULT for item in check.evidence)
    finally:
        workspace.cleanup()
        shutil.rmtree(run_root, ignore_errors=False)
