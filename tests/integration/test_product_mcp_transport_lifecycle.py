from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from integrations.onec_mcp import transport as transport_module
from integrations.onec_mcp.transport import (
    McpServerSpec,
    McpTransportError,
    NativeServer,
    NativeTool,
    SdkStdioTransport,
    TransportFailureKind,
)
from tools.onec import OperationControls


class _AsyncContext:
    def __init__(self, value: Any, on_exit: Any) -> None:
        self._value = value
        self._on_exit = on_exit

    async def __aenter__(self) -> Any:
        return self._value

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        del exc_type, exc, tb
        self._on_exit()
        return False


class _FakeMcpSession:
    def __init__(self, counters: dict[str, int], *, fail_call: bool = False) -> None:
        self._counters = counters
        self._fail_call = fail_call

    async def initialize(self) -> None:
        self._counters["initialize"] += 1

    async def list_tools(self) -> Any:
        self._counters["list_tools"] += 1
        return SimpleNamespace(
            tools=[
                SimpleNamespace(name=NativeTool.FILES_SEARCH.value),
                SimpleNamespace(name=NativeTool.FILES_READ.value),
            ]
        )

    async def call_tool(self, name: str, *, arguments: dict[str, object]) -> Any:
        del arguments
        self._counters["calls"] += 1
        if self._fail_call:
            self._fail_call = False
            raise RuntimeError("simulated MCP child crash")
        return SimpleNamespace(
            content=[SimpleNamespace(text='{"ok":true,"tool":"' + name + '"}')],
            isError=False,
        )


def _install_fake_mcp_sdk(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail_first_session_call: bool = False,
) -> dict[str, int]:
    counters = {
        "stdio_open": 0,
        "stdio_close": 0,
        "session_open": 0,
        "session_close": 0,
        "initialize": 0,
        "list_tools": 0,
        "calls": 0,
    }

    def stdio_client(params: Any, *, errlog: Any) -> _AsyncContext:
        del params, errlog
        counters["stdio_open"] += 1
        return _AsyncContext(
            (object(), object()),
            lambda: counters.__setitem__("stdio_close", counters["stdio_close"] + 1),
        )

    def client_session(read_stream: Any, write_stream: Any) -> _AsyncContext:
        del read_stream, write_stream
        index = counters["session_open"]
        counters["session_open"] += 1
        session = _FakeMcpSession(
            counters,
            fail_call=fail_first_session_call and index == 0,
        )
        return _AsyncContext(
            session,
            lambda: counters.__setitem__("session_close", counters["session_close"] + 1),
        )

    mcp_module = SimpleNamespace(ClientSession=client_session)
    stdio_module = SimpleNamespace(
        StdioServerParameters=lambda **kwargs: kwargs,
        stdio_client=stdio_client,
    )

    def import_module(name: str) -> Any:
        if name == "mcp":
            return mcp_module
        if name == "mcp.client.stdio":
            return stdio_module
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(
        transport_module,
        "importlib",
        SimpleNamespace(import_module=import_module),
    )
    return counters


def _server(tmp_path: Path) -> McpServerSpec:
    return McpServerSpec(
        NativeServer.FILES,
        tmp_path / "python.exe",
        tmp_path / "files_server.py",
        tmp_path,
        (),
    )


@pytest.mark.asyncio
async def test_sdk_stdio_transport_reuses_one_session_across_product_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counters = _install_fake_mcp_sdk(monkeypatch)
    transport = SdkStdioTransport()
    server = _server(tmp_path)
    controls = OperationControls(timeout_seconds=1.0)

    tools = await transport.list_tools(server, controls)
    first = await transport.call(server, NativeTool.FILES_SEARCH, {"pattern": "A"}, controls)
    second = await transport.call(server, NativeTool.FILES_READ, {"path": "A.bsl"}, controls)

    assert tools == frozenset({NativeTool.FILES_SEARCH, NativeTool.FILES_READ})
    assert first.payload["ok"] is True
    assert second.payload["ok"] is True
    assert counters["stdio_open"] == 1
    assert counters["session_open"] == 1
    assert counters["initialize"] == 1
    assert counters["list_tools"] == 1
    assert counters["calls"] == 2

    await transport.close()
    assert counters["session_close"] == 1
    assert counters["stdio_close"] == 1

    with pytest.raises(McpTransportError) as closed:
        await transport.list_tools(server, controls)
    assert closed.value.kind is TransportFailureKind.CLOSED


@pytest.mark.asyncio
async def test_sdk_stdio_transport_discards_crashed_session_and_reconnects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counters = _install_fake_mcp_sdk(monkeypatch, fail_first_session_call=True)
    transport = SdkStdioTransport()
    server = _server(tmp_path)
    controls = OperationControls(timeout_seconds=1.0)

    with pytest.raises(McpTransportError) as crashed:
        await transport.call(server, NativeTool.FILES_SEARCH, {"pattern": "A"}, controls)
    assert crashed.value.kind is TransportFailureKind.CRASH
    assert counters["session_close"] == 1

    recovered = await transport.call(server, NativeTool.FILES_SEARCH, {"pattern": "A"}, controls)
    assert recovered.payload["ok"] is True
    assert counters["stdio_open"] == 2
    assert counters["session_open"] == 2
    assert counters["initialize"] == 2

    await transport.close()
    assert counters["session_close"] == 2
    assert counters["stdio_close"] == 2
