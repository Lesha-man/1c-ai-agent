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
from tests.test_onec_mcp import FakeTransport, _settings
from tools.onec import CapabilityName, OperationControls


class _ToggleProbeFailureTransport(FakeTransport):
    def __init__(self) -> None:
        super().__init__()
        self.load_failure: TransportFailureKind | None = None

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        if self.load_failure is not None and server.server is NativeServer.LOAD:
            raise McpTransportError(
                self.load_failure,
                f"injected {self.load_failure.value} probe failure",
                request_started=False,
            )
        return await super().list_tools(server, controls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_kind",
    (
        TransportFailureKind.STARTUP,
        TransportFailureKind.PROTOCOL,
        TransportFailureKind.CRASH,
        TransportFailureKind.MISSING_TOOL,
        TransportFailureKind.CLOSED,
    ),
)
async def test_definitive_reprobe_invalidates_last_known_load_tool(
    tmp_path: Path,
    failure_kind: TransportFailureKind,
) -> None:
    transport = _ToggleProbeFailureTransport()
    adapter = OneCMcpTools(_settings(tmp_path, mutation=True), transport=transport)

    initial = await adapter.probe_capabilities()
    assert initial.require(CapabilityName.LOAD_CHANGES).available

    transport.load_failure = failure_kind
    after_failure = await adapter.probe_capabilities()

    load = after_failure.get(CapabilityName.LOAD_CHANGES)
    assert load is not None and not load.available


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_kind",
    (TransportFailureKind.TIMEOUT, TransportFailureKind.CANCELLED),
)
async def test_transient_reprobe_preserves_last_known_load_tool(
    tmp_path: Path,
    failure_kind: TransportFailureKind,
) -> None:
    transport = _ToggleProbeFailureTransport()
    adapter = OneCMcpTools(_settings(tmp_path, mutation=True), transport=transport)

    initial = await adapter.probe_capabilities()
    assert initial.require(CapabilityName.LOAD_CHANGES).available

    transport.load_failure = failure_kind
    after_failure = await adapter.probe_capabilities()

    assert after_failure.require(CapabilityName.LOAD_CHANGES).available


@pytest.mark.asyncio
async def test_termination_unconfirmed_reprobe_propagates_reconciliation_requirement(
    tmp_path: Path,
) -> None:
    transport = _ToggleProbeFailureTransport()
    adapter = OneCMcpTools(_settings(tmp_path, mutation=True), transport=transport)

    initial = await adapter.probe_capabilities()
    assert initial.require(CapabilityName.LOAD_CHANGES).available

    transport.load_failure = TransportFailureKind.TERMINATION_UNCONFIRMED
    with pytest.raises(McpTransportError) as captured:
        await adapter.probe_capabilities()

    assert captured.value.kind is TransportFailureKind.TERMINATION_UNCONFIRMED
