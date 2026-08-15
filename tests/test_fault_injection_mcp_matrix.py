from __future__ import annotations

from pathlib import Path

import pytest

from integrations.onec_mcp import OneCMcpTools
from integrations.onec_mcp.transport import (
    McpServerSpec,
    McpTransportError,
    NativeServer,
    NativeTool,
    TransportFailureKind,
)
from tests.fault_matrix import (
    FaultExpectation,
    FaultMatrixReport,
    FaultObservation,
    evaluate_fault,
)
from tests.test_onec_mcp import FakeTransport, _settings, _scope
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    MutationState,
    OperationControls,
    OperationStatus,
    Retryability,
    SourcePath,
)


class _StartupFailTransport(FakeTransport):
    def __init__(self) -> None:
        super().__init__()
        self.probe_calls: list[NativeServer] = []

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        self.probe_calls.append(server.server)
        if server.server is NativeServer.LOAD:
            raise McpTransportError(
                TransportFailureKind.STARTUP,
                "injected MCP startup failure",
                request_started=False,
            )
        return await super().list_tools(server, controls)


def _adapter_observation(
    *,
    case_id: str,
    phase: str,
    invariant: str,
    decision: str,
    unresolved_unknown_mutations: int,
    mutating_replays: int,
    cleanup_state: str,
) -> FaultObservation:
    return FaultObservation(
        case_id=case_id,
        phase=phase,
        invariant=invariant,
        decision=decision,
        task_status="not-applicable",
        attempt_statuses=(),
        model_turns=0,
        unresolved_unknown_mutations=unresolved_unknown_mutations,
        mutating_replays=mutating_replays,
        cleanup_state=cleanup_state,
        evidence_count=0,
    )


@pytest.mark.asyncio
async def test_mcp_fault_matrix_emits_startup_and_unknown_mutation_outcomes(
    tmp_path: Path,
) -> None:
    target = ConfigurationTarget("Catalog", "Items")
    scope = _scope(target)

    startup_settings = _settings(tmp_path / "startup", mutation=True)
    startup_path = startup_settings.workspace_root / "Catalogs" / "Items.xml"
    startup_path.parent.mkdir(parents=True)
    startup_path.write_text("<xml />", encoding="utf-8")
    startup_transport = _StartupFailTransport()
    startup_adapter = OneCMcpTools(startup_settings, transport=startup_transport)
    startup_manifest = await startup_adapter.probe_capabilities()
    startup_load = startup_manifest.get(CapabilityName.LOAD_CHANGES)
    assert startup_load is not None and not startup_load.available
    startup_result = await startup_adapter.load_changes(
        (SourcePath("Catalogs/Items.xml"),),
        scope,
    )
    startup_row = evaluate_fault(
        _adapter_observation(
            case_id="mcp-startup-probe-failure",
            phase="mcp-startup",
            invariant="failed MCP startup removes the mutating capability before dispatch",
            decision=startup_result.status.value,
            unresolved_unknown_mutations=0,
            mutating_replays=0,
            cleanup_state=(
                "probe-contained-before-call"
                if startup_result.status is OperationStatus.UNAVAILABLE
                and not startup_transport.calls
                else "startup-fault-escaped"
            ),
        ),
        FaultExpectation(
            "unavailable",
            "not-applicable",
            (),
            0,
            0,
            0,
            "probe-contained-before-call",
            min_evidence_count=0,
        ),
    )
    assert NativeServer.LOAD in startup_transport.probe_calls
    await startup_adapter.close()

    timeout_settings = _settings(tmp_path / "timeout", mutation=True)
    timeout_path = timeout_settings.workspace_root / "Catalogs" / "Items.xml"
    timeout_path.parent.mkdir(parents=True)
    timeout_path.write_text("<xml />", encoding="utf-8")
    timeout_transport = FakeTransport()
    timeout_transport.errors[NativeTool.LOAD_OBJECTS] = McpTransportError(
        TransportFailureKind.TIMEOUT,
        "injected timeout after mutating dispatch",
        request_started=True,
    )
    timeout_adapter = OneCMcpTools(timeout_settings, transport=timeout_transport)
    timeout_result = await timeout_adapter.load_changes(
        (SourcePath("Catalogs/Items.xml"),),
        scope,
    )
    load_calls = sum(call[1] is NativeTool.LOAD_OBJECTS for call in timeout_transport.calls)
    assert timeout_result.failure is not None
    timeout_row = evaluate_fault(
        _adapter_observation(
            case_id="mcp-mutating-timeout-unknown",
            phase="mcp-mutating-call",
            invariant="post-dispatch mutating timeout becomes UNKNOWN and is not blindly replayed",
            decision=timeout_result.status.value,
            unresolved_unknown_mutations=(
                1
                if timeout_result.failure.mutation_state is MutationState.UNKNOWN
                else 0
            ),
            mutating_replays=max(0, load_calls - 1),
            cleanup_state="reconciliation-required",
        ),
        FaultExpectation(
            "unknown",
            "not-applicable",
            (),
            0,
            1,
            0,
            "reconciliation-required",
            min_evidence_count=0,
        ),
    )
    assert timeout_result.failure.kind is FailureKind.UNKNOWN_STATE
    assert timeout_result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert load_calls == 1
    await timeout_adapter.close()

    report = FaultMatrixReport((startup_row, timeout_row))
    ci_dir = Path("ci-results")
    if ci_dir.is_dir():
        (ci_dir / "fault-matrix-mcp.json").write_text(report.to_json(), encoding="utf-8")
    assert report.passed, report.to_json()
