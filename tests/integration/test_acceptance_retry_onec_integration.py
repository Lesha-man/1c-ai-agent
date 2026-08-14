from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest

from agent.executor import SourceEdit
from agent.orchestrator import OrchestrationDecision, RepairOrchestrator
from agent.retry import RetryController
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
    ModelControls,
    ModelFinishReason,
    ModelRequest,
    ModelTurnResult,
    RawModelResponse,
    normalize_response,
)
from tools.onec import OneCTools, OperationControls, OperationScope, ResourceRef
from tools.workspace import Workspace, WorkspacePath

NOW = "2026-08-14T05:00:00Z"
MARKER = "// acceptance retry issue-27 corrected"


class _SingleRepairModel:
    def __init__(self, *, expected_sha256: str, corrected: str) -> None:
        self._expected_sha256 = expected_sha256
        self._corrected = corrected
        self.calls = 0

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        self.calls += 1
        payload = {
            "decision": "retry",
            "diagnosis": "Designer compilation evidence identifies the deliberate bad call",
            "justification": "replace the invalid source and rerun the real Designer check",
            "evidence_ids": [],
            "edits": [
                {
                    "path": MODULE.value,
                    "expected_sha256": self._expected_sha256,
                    "content": self._corrected,
                }
            ],
            "verification_only": False,
        }
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(payload),
            ),
            duration_seconds=0.0,
        )


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_real_fixture_failure_is_corrected_reloaded_and_rechecked(tmp_path: Path) -> None:
    executable = _require_windows_onec()
    run_root = tmp_path / "acceptance-retry-issue-27"
    seed_infobase = run_root / "seed"
    infobase = run_root / "repair base with spaces"
    workspace_root = run_root / "workspace"
    verify_workspace = run_root / "verify-workspace"
    upstream = run_root / "vendor" / "1C_mcp"
    configured_diagnostics = os.environ.get("CI_RESULTS_DIR")
    diagnostics_parent = (
        Path(configured_diagnostics)
        if configured_diagnostics
        else tmp_path / "acceptance-retry-integration-results"
    )
    diagnostics = diagnostics_parent / f"acceptance-retry-{uuid4().hex}"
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
        original_text = original.decode("utf-8").rstrip()
        broken = (
            original_text
            + "\n\nProcedure Issue27DeliberateFailure()\n"
            + "    MissingIssue27Procedure();\n"
            + "EndProcedure\n"
        )
        corrected = original_text + f"\n{MARKER}\n"
        first_edit = SourceEdit(
            MODULE,
            hashlib.sha256(original).hexdigest(),
            broken,
        )
        model = _SingleRepairModel(
            expected_sha256=hashlib.sha256(broken.encode("utf-8")).hexdigest(),
            corrected=corrected,
        )

        result = await RepairOrchestrator(
            cast(OneCTools, tools),
            cast(Workspace, source_workspace),
            RetryController(model),
        ).run(
            state,
            plan,
            (first_edit,),
            now=lambda: NOW,
            controls=controls,
        )

        assert result.decision is OrchestrationDecision.COMPLETED
        assert len(result.state.attempts) == 2
        assert result.state.attempts[0].failure_diagnosis is not None
        assert result.state.attempts[1].status.value == "succeeded"
        assert model.calls == 1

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
        verified_text = (verify_workspace / MODULE.value).read_text(encoding="utf-8")
        assert MARKER in verified_text
        assert "MissingIssue27Procedure" not in verified_text
    finally:
        if verifier is not None:
            await verifier.close()
        if mcp is not None:
            await mcp.close()
        if source_workspace is not None:
            source_workspace.cleanup()
        shutil.rmtree(run_root, ignore_errors=False)
