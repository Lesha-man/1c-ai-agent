from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest

from agent.executor import CodeExecutor, ExecutionDecision, SourceEdit
from agent.planner import (
    ExpectedMutationClass,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlanStep,
    PlanStepKind,
    VerificationStep,
)
from agent.state import AcceptanceCriterion, PlanRevision, TaskState, TaskStatus, VerificationKind
from integrations.onec_cli import OneCCliAdapter, OneCCliSettings, resolve_onec_executable
from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools, materialize_onec_mcp
from integrations.workspace import FilesystemWorkspace
from tools.onec import (
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    MutationEffect,
    MutationState,
    OneCTools,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
    SourcePath,
)
from tools.workspace import Workspace, WorkspaceError, WorkspacePath

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"
TARGET = ConfigurationTarget("CommonModule", "М")
MODULE = SourcePath("CommonModules/М/Ext/Module.bsl")
MARKER = "// executor issue-25 integration marker"
NOW = "2026-08-14T04:30:00Z"


def _require_windows_onec() -> Path:
    if os.name != "nt":
        pytest.skip("executor integration requires the configured Windows 1C runner")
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


def _mcp_settings(
    *,
    upstream: Path,
    executable: Path,
    infobase: Path,
    workspace: Path,
    evidence: Path,
) -> OneCMcpSettings:
    return OneCMcpSettings(
        upstream_root=upstream,
        python_executable=Path(sys.executable).resolve(),
        source_root=workspace,
        workspace_root=workspace,
        evidence_root=evidence,
        onec_executable=executable,
        disposable_test_infobase=infobase,
    )


class _ExecutorTools:
    def __init__(
        self,
        workspace: Workspace,
        mcp: OneCMcpTools,
        cli: OneCCliAdapter,
    ) -> None:
        self._workspace = workspace
        self._mcp = mcp
        self._cli = cli
        self.update_database_calls = 0

    def capabilities(self) -> CapabilityManifest:
        mcp_manifest = self._mcp.capabilities()
        cli_manifest = self._cli.capabilities()
        return CapabilityManifest(
            (
                Capability(
                    CapabilityName.WRITE_TEXT,
                    True,
                    MutationEffect.WORKSPACE,
                    True,
                    True,
                    True,
                ),
                mcp_manifest.require(CapabilityName.LOAD_CHANGES),
                cli_manifest.require(CapabilityName.CHECK_CONFIGURATION),
            )
        )

    async def write_text(
        self,
        path: SourcePath,
        content: str,
        controls: OperationControls,
    ) -> OperationResult[None]:
        del controls
        scope = OperationScope.partial((ResourceRef.from_source_path(path),))
        try:
            self._workspace.write_bytes(WorkspacePath(path.value), content.encode("utf-8"))
        except WorkspaceError as exc:
            return OperationResult(
                CapabilityName.WRITE_TEXT,
                OperationStatus.UNKNOWN,
                0.0,
                scope,
                failure=OperationFailure(
                    FailureKind.UNKNOWN_STATE,
                    f"workspace write state is ambiguous: {exc}",
                    Retryability.AFTER_RECONCILIATION,
                    MutationState.UNKNOWN,
                ),
            )
        return OperationResult(
            CapabilityName.WRITE_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            scope,
            affected_resources=scope.resources,
        )

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[None]:
        return await self._mcp.load_changes(paths, scope, controls)

    async def check_configuration(
        self,
        controls: OperationControls,
    ) -> OperationResult[None]:
        return await self._cli.check_configuration(controls)

    async def update_database(
        self,
        controls: OperationControls,
    ) -> OperationResult[None]:
        del controls
        self.update_database_calls += 1
        raise AssertionError("code-only executor must not call UpdateDBCfg")


def _state_and_plan() -> tuple[TaskState, Plan]:
    criterion = AcceptanceCriterion(
        "designer",
        1,
        "The source-only fixture module edit passes the Designer configuration check.",
        VerificationKind.DESIGNER,
    )
    goal = "Source-only: add a harmless marker comment to the deterministic fixture module"
    plan = Plan(
        "plan-25-real",
        1,
        "task-25-real",
        goal,
        "Change one already-dumped BSL module and validate the loaded configuration.",
        PlanChangeClass.CODE_ONLY,
        ExpectedMutationClass.SOURCE_EDIT,
        (
            PlannedResource(
                "module",
                PlannedResourceKind.SOURCE_PATH,
                MODULE.value,
                True,
                "The fixture CommonModule is the explicit integration target.",
                ("fixture-target",),
            ),
        ),
        (
            PlanStep(
                "write",
                PlanStepKind.IMPLEMENTATION,
                "Write the authorized BSL replacement only.",
                ("module",),
                (CapabilityName.WRITE_TEXT,),
                (),
                True,
            ),
            PlanStep(
                "load",
                PlanStepKind.IMPLEMENTATION,
                "Partially load only the owning CommonModule.",
                ("module",),
                (CapabilityName.LOAD_CHANGES,),
                ("write",),
                True,
            ),
        ),
        (
            CapabilityName.WRITE_TEXT,
            CapabilityName.LOAD_CHANGES,
            CapabilityName.CHECK_CONFIGURATION,
        ),
        (),
        (),
        (),
        (
            VerificationStep(
                "designer-check",
                VerificationKind.DESIGNER,
                "Run Designer CheckConfig after the partial load.",
                ("module",),
                ("designer",),
                CapabilityName.CHECK_CONFIGURATION,
            ),
        ),
        (criterion,),
        ("fixture-target",),
    )
    state = TaskState.create(
        task_id=plan.task_id,
        goal=goal,
        created_at=NOW,
        acceptance_criteria=(criterion,),
    )
    state = state.transition(TaskStatus.PLANNING, updated_at=NOW)
    state = state.add_plan_revision(
        PlanRevision(1, plan.plan_id, NOW, plan.rationale),
        updated_at=NOW,
    )
    state = state.transition(TaskStatus.EXECUTING, updated_at=NOW)
    return state, plan


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_executor_edits_loads_checks_and_redumps_fresh_fixture(tmp_path: Path) -> None:
    executable = _require_windows_onec()
    run_root = tmp_path / "executor-issue-25"
    seed_infobase = run_root / "seed"
    infobase = run_root / "executor base with spaces"
    workspace_root = run_root / "workspace"
    verify_workspace = run_root / "verify-workspace"
    upstream = run_root / "vendor" / "1C_mcp"
    configured_diagnostics = os.environ.get("CI_RESULTS_DIR")
    diagnostics_parent = (
        Path(configured_diagnostics)
        if configured_diagnostics
        else tmp_path / "executor-integration-results"
    )
    diagnostics = diagnostics_parent / f"executor-{uuid4().hex}"
    run_root.mkdir()
    workspace_root.mkdir()
    verify_workspace.mkdir()
    diagnostics.mkdir(parents=True)

    mcp: OneCMcpTools | None = None
    verifier: OneCMcpTools | None = None
    source_workspace: FilesystemWorkspace | None = None
    try:
        materialize_onec_mcp(upstream)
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
            "10-load-fixture",
        )

        scope = OperationScope.partial((ResourceRef.from_target(TARGET),))
        controls = OperationControls(timeout_seconds=150)
        mcp = OneCMcpTools(
            _mcp_settings(
                upstream=upstream,
                executable=executable,
                infobase=infobase,
                workspace=workspace_root,
                evidence=diagnostics / "mcp",
            )
        )
        await mcp.probe_capabilities(controls)
        dumped = await mcp.dump_objects((TARGET,), scope, controls)
        assert dumped.succeeded
        assert MODULE in (dumped.value or ())

        source_workspace = FilesystemWorkspace(
            workspace_root,
            state_root=run_root / "workspace-state",
            allowed_roots=(WorkspacePath("CommonModules/М"),),
        )
        cli = OneCCliAdapter(
            OneCCliSettings(
                infobase_path=infobase,
                evidence_root=diagnostics / "cli",
                executable=executable,
                disposable_test_infobase=True,
            )
        )
        tools = _ExecutorTools(cast(Workspace, source_workspace), mcp, cli)
        state, plan = _state_and_plan()
        original = source_workspace.read_bytes(WorkspacePath(MODULE.value))
        updated = original.decode("utf-8").rstrip() + f"\n{MARKER}\n"
        edit = SourceEdit(MODULE, hashlib.sha256(original).hexdigest(), updated)

        result = await CodeExecutor(
            cast(OneCTools, tools),
            cast(Workspace, source_workspace),
        ).execute(
            state,
            plan,
            (edit,),
            attempt_id="attempt-real-1",
            now=NOW,
            controls=controls,
        )

        assert result.decision is ExecutionDecision.SUCCEEDED
        assert result.state.status is TaskStatus.VERIFYING
        assert tools.update_database_calls == 0
        assert result.diff is not None
        assert [item.path.value for item in result.diff.stats] == [MODULE.value]
        assert MARKER in result.diff.patch

        verifier = OneCMcpTools(
            _mcp_settings(
                upstream=upstream,
                executable=executable,
                infobase=infobase,
                workspace=verify_workspace,
                evidence=diagnostics / "verify-mcp",
            )
        )
        await verifier.probe_capabilities(controls)
        redumped = await verifier.dump_objects((TARGET,), scope, controls)
        assert redumped.succeeded
        assert MODULE in (redumped.value or ())
        assert MARKER in (verify_workspace / MODULE.value).read_text(encoding="utf-8")
    finally:
        if verifier is not None:
            await verifier.close()
        if mcp is not None:
            await mcp.close()
        if source_workspace is not None:
            source_workspace.cleanup()
        shutil.rmtree(run_root, ignore_errors=False)
