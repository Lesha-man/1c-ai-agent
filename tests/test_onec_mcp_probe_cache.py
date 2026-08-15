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


class _ToggleStartupTransport(FakeTransport):
    def __init__(self) -> None:
        super().__init__()
        self.fail_load_startup = False

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        if self.fail_load_startup and server.server is NativeServer.LOAD:
            raise McpTransportError(
                TransportFailureKind.STARTUP,
                "injected definitive startup failure",
                request_started=False,
            )
        return await super().list_tools(server, controls)


@pytest.mark.asyncio
async def test_definitive_startup_reprobe_invalidates_last_known_load_tool(tmp_path: Path) -> None:
    transport = _ToggleStartupTransport()
    adapter = OneCMcpTools(_settings(tmp_path, mutation=True), transport=transport)

    initial = await adapter.probe_capabilities()
    assert initial.require(CapabilityName.LOAD_CHANGES).available

    transport.fail_load_startup = True
    after_failure = await adapter.probe_capabilities()

    load = after_failure.get(CapabilityName.LOAD_CHANGES)
    assert load is not None and not load.available
