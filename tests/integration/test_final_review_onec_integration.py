from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest

from agent.executor import CodeExecutor, ExecutionDecision, SourceEdit
from agent.final_review_runtime import FinalReviewer, FinalReviewGate, final_review_report_payload
from integrations.onec_cli import OneCCliAdapter, OneCCliSettings
from integrations.onec_mcp import OneCMcpTools, materialize_onec_mcp
from integrations.workspace import FilesystemWorkspace
from tests.integration.test_executor_onec_integration import (
    FIXTURE,
    MODULE,
    TARGET,
    _ExecutorTools,
    _mcp_settings,
    _require_windows_onec,
    _run_setup_phase,
    _state_and_plan,
)
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ContextSegmentKind,
    ModelControls,
    ModelFinishReason,
    ModelRequest,
    ModelTurnResult,
    RawModelResponse,
    normalize_response,
)
from tools.onec import (
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    ResourceRef,
    SourcePath,
)
from tools.workspace import Workspace, WorkspacePath

ROOT = Path(__file__).resolve().parents[2]
MARKER = "// issue-195 reviewed-before-real-load"
NOW = "2026-09-10T10:30:00Z"


class _PassReviewModel:
    def __init__(self, calls: list[str]) -> None:
        self._calls = calls
        self.calls = 0

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        self.calls += 1
        self._calls.append("adversarial_review")
        state = next(
            item for item in request.segments if item.kind is ContextSegmentKind.TASK_STATE
        )
        fingerprint = json.loads(state.content)["candidate_fingerprint"]
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(
                    {
                        "decision": "pass",
                        "candidate_fingerprint": fingerprint,
                        "reason": "deterministic integration review PASS",
                        "findings": [],
                    }
                ),
            ),
            duration_seconds=0.0,
        )


class _OrderedExecutorTools(_ExecutorTools):
    def __init__(
        self,
        workspace: Workspace,
        mcp: OneCMcpTools,
        cli: OneCCliAdapter,
        calls: list[str],
    ) -> None:
        super().__init__(workspace, mcp, cli)
        self._calls = calls

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[None]:
        self._calls.append("load_changes")
        return await super().load_changes(paths, scope, controls)

    async def check_configuration(
        self,
        controls: OperationControls,
    ) -> OperationResult[None]:
        self._calls.append("check_configuration")
        return await super().check_configuration(controls)


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_review_pass_precedes_real_load_and_designer_verification(tmp_path: Path) -> None:
    executable = _require_windows_onec()
    run_root = tmp_path / "issue-195-review-before-real-load"
    seed_infobase = run_root / "seed"
    infobase = run_root / "reviewed base with spaces"
    workspace_root = run_root / "workspace"
    verify_workspace = run_root / "verify-workspace"
    upstream = run_root / "vendor" / "1C_mcp"
    configured_diagnostics = os.environ.get("CI_RESULTS_DIR")
    diagnostics_parent = (
        Path(configured_diagnostics)
        if configured_diagnostics
        else tmp_path / "issue-195-integration-results"
    )
    diagnostics = diagnostics_parent / f"review-before-load-{uuid4().hex}"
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
        calls: list[str] = []
        tools = _OrderedExecutorTools(cast(Workspace, source_workspace), mcp, cli, calls)
        review_model = _PassReviewModel(calls)
        gate = FinalReviewGate(
            cast(Workspace, source_workspace),
            FinalReviewer(review_model),
            mutation_target="base_configuration",
        )
        state, plan = _state_and_plan()
        original = source_workspace.read_bytes(WorkspacePath(MODULE.value))
        updated = original.decode("utf-8").rstrip() + f"\n{MARKER}\n"
        edit = SourceEdit(MODULE, hashlib.sha256(original).hexdigest(), updated)

        result = await CodeExecutor(
            cast(OneCTools, tools),
            cast(Workspace, source_workspace),
            before_load_review=gate.run_before_load,
        ).execute(
            state,
            plan,
            (edit,),
            attempt_id="issue-195-real-attempt-1",
            now=NOW,
            controls=controls,
        )

        assert result.decision is ExecutionDecision.SUCCEEDED
        assert review_model.calls == 1
        assert calls.count("adversarial_review") == 1
        assert calls.count("load_changes") == 1
        assert calls.index("adversarial_review") < calls.index("load_changes")
        assert calls.index("load_changes") < calls.index("check_configuration")
        telemetry = final_review_report_payload(result.state)
        assert telemetry["rounds"] == 1
        assert telemetry["verdict"] == "pass"
        assert telemetry["expensive_verification_invocations"] == 1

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
