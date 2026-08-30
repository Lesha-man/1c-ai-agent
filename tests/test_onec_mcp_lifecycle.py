from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Self

import pytest

from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools
from integrations.onec_mcp.hardened_transport import DevNullStdioTransport
from integrations.onec_mcp.transport import (
    McpServerSpec,
    McpTransportError,
    NativeServer,
    NativeTool,
    SdkStdioTransport,
    TransportFailureKind,
)
from tools.onec import OperationControls, OperationStatus, SourcePath


class _Cancellation:
    def __init__(self) -> None:
        self.cancelled = False

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled


class _FakeStdioContext:
    def __init__(self, runtime: _FakeRuntime) -> None:
        self._runtime = runtime
        self._generation = 0

    async def __aenter__(self) -> tuple[int, int]:
        self._runtime.spawns += 1
        self._generation = self._runtime.spawns
        self._runtime.stdio_enter_tasks[self._generation] = id(asyncio.current_task())
        return self._generation, self._generation

    async def __aexit__(self, *_exc: object) -> None:
        self._runtime.stdio_exit_tasks[self._generation] = id(asyncio.current_task())


class _FakeSession:
    def __init__(self, runtime: _FakeRuntime, generation: int) -> None:
        self._runtime = runtime
        self._generation = generation

    async def __aenter__(self) -> Self:
        self._runtime.session_enter_tasks[self._generation] = id(asyncio.current_task())
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self._runtime.session_exit_tasks[self._generation] = id(asyncio.current_task())

    async def initialize(self) -> None:
        self._runtime.initialize_calls.append(self._generation)

    async def list_tools(self) -> object:
        self._runtime.list_calls.append(self._generation)
        return SimpleNamespace(
            tools=[
                SimpleNamespace(name=NativeTool.FILES_SEARCH.value),
                SimpleNamespace(name=NativeTool.FILES_READ.value),
            ]
        )

    async def call_tool(self, tool: str, *, arguments: dict[str, object]) -> object:
        del arguments
        self._runtime.calls.append((self._generation, tool))
        self._runtime.active_calls += 1
        self._runtime.max_active_calls = max(
            self._runtime.max_active_calls,
            self._runtime.active_calls,
        )
        try:
            if self._generation in self._runtime.blocked_generations:
                self._runtime.call_started.set()
                await self._runtime.release.wait()
            if self._runtime.crash_once:
                self._runtime.crash_once = False
                raise RuntimeError("child crashed")
            if self._runtime.tool_error_once:
                self._runtime.tool_error_once = False
                return SimpleNamespace(
                    content=[SimpleNamespace(text="provider-secret-detail")],
                    isError=True,
                )
            if tool == NativeTool.FILES_SEARCH.value:
                payload = {
                    "ok": True,
                    "count": 1,
                    "hits": [
                        {
                            "rel": "module.bsl",
                            "line": 1,
                            "text": "Procedure Test()",
                        }
                    ],
                }
            elif tool == NativeTool.FILES_READ.value:
                payload = {
                    "ok": True,
                    "path": "module.bsl",
                    "content": "Procedure Test()",
                }
            else:
                payload = {"ok": True, "tool": tool}
            return SimpleNamespace(
                content=[SimpleNamespace(text=json.dumps(payload))],
                isError=False,
            )
        finally:
            self._runtime.active_calls -= 1


class _FakeRuntime:
    def __init__(self) -> None:
        self.spawns = 0
        self.initialize_calls: list[int] = []
        self.list_calls: list[int] = []
        self.calls: list[tuple[int, str]] = []
        self.stdio_enter_tasks: dict[int, int] = {}
        self.stdio_exit_tasks: dict[int, int] = {}
        self.session_enter_tasks: dict[int, int] = {}
        self.session_exit_tasks: dict[int, int] = {}
        self.blocked_generations: set[int] = set()
        self.call_started = asyncio.Event()
        self.release = asyncio.Event()
        self.crash_once = False
        self.tool_error_once = False
        self.active_calls = 0
        self.max_active_calls = 0

    def stdio_client(self, _params: object, *, errlog: object) -> _FakeStdioContext:
        del errlog
        return _FakeStdioContext(self)

    def client_session(self, read_stream: int, _write_stream: int) -> _FakeSession:
        return _FakeSession(self, read_stream)

    def modules(self) -> tuple[object, object]:
        return (
            SimpleNamespace(ClientSession=self.client_session),
            SimpleNamespace(
                StdioServerParameters=lambda **kwargs: kwargs,
                stdio_client=self.stdio_client,
            ),
        )


def _spec(tmp_path: Path) -> McpServerSpec:
    script = tmp_path / "server.py"
    script.write_text("# fake\n", encoding="utf-8")
    return McpServerSpec(
        NativeServer.FILES,
        Path(sys.executable).resolve(),
        script.resolve(),
        tmp_path.resolve(),
        (),
    )


def _settings(tmp_path: Path) -> OneCMcpSettings:
    upstream = tmp_path / "upstream"
    for relative in (
        "packages/mcp-1c-files/server.py",
        "packages/mcp-1c-dump/server.py",
        "packages/mcp-1c-load/server.py",
        "packages/shared/onec_mcp_shared/__init__.py",
    ):
        path = upstream / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# fixture\n", encoding="utf-8")
    (upstream / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (upstream / ".onec-mcp-revision").write_text(
        "a838104bd9ed0083892fc5519d09662b821edeff\n",
        encoding="utf-8",
    )
    source = tmp_path / "source"
    workspace = tmp_path / "workspace"
    source.mkdir()
    workspace.mkdir()
    (source / "module.bsl").write_text("Procedure Test()\n", encoding="utf-8")
    return OneCMcpSettings(
        upstream_root=upstream,
        python_executable=Path(sys.executable).resolve(),
        source_root=source,
        workspace_root=workspace,
        evidence_root=tmp_path / "evidence",
    )


def _transport(runtime: _FakeRuntime, monkeypatch: pytest.MonkeyPatch) -> SdkStdioTransport:
    transport = SdkStdioTransport()
    monkeypatch.setattr(transport, "_load_sdk", runtime.modules)
    return transport


def _assert_same_owner_task(runtime: _FakeRuntime, generation: int) -> None:
    assert runtime.stdio_enter_tasks[generation] == runtime.stdio_exit_tasks[generation]
    assert runtime.session_enter_tasks[generation] == runtime.session_exit_tasks[generation]
    assert runtime.stdio_enter_tasks[generation] == runtime.session_enter_tasks[generation]


@pytest.mark.asyncio
async def test_sdk_reuses_one_initialized_owner_session_for_search_read_sequence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _FakeRuntime()
    transport = _transport(runtime, monkeypatch)
    spec = _spec(tmp_path)

    tools = await transport.list_tools(spec, OperationControls(timeout_seconds=1))
    first = await transport.call(
        spec,
        NativeTool.FILES_SEARCH,
        {"pattern": "Catalog"},
        OperationControls(timeout_seconds=1),
    )
    second = await transport.call(
        spec,
        NativeTool.FILES_READ,
        {"path": "module.bsl"},
        OperationControls(timeout_seconds=1),
    )

    assert tools == frozenset({NativeTool.FILES_SEARCH, NativeTool.FILES_READ})
    assert first.payload["count"] == 1
    assert second.payload["content"] == "Procedure Test()"
    assert runtime.spawns == 1
    assert runtime.initialize_calls == [1]
    assert runtime.list_calls == [1]
    assert runtime.calls == [
        (1, NativeTool.FILES_SEARCH.value),
        (1, NativeTool.FILES_READ.value),
    ]

    await transport.close()
    _assert_same_owner_task(runtime, 1)


@pytest.mark.asyncio
async def test_sdk_serializes_concurrent_calls_per_persistent_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _FakeRuntime()
    runtime.blocked_generations.add(1)
    transport = _transport(runtime, monkeypatch)
    spec = _spec(tmp_path)

    first = asyncio.create_task(
        transport.call(
            spec,
            NativeTool.FILES_SEARCH,
            {},
            OperationControls(timeout_seconds=1),
        )
    )
    await runtime.call_started.wait()
    second = asyncio.create_task(
        transport.call(
            spec,
            NativeTool.FILES_READ,
            {},
            OperationControls(timeout_seconds=1),
        )
    )
    await asyncio.sleep(0)
    assert runtime.calls == [(1, NativeTool.FILES_SEARCH.value)]

    runtime.release.set()
    await first
    await second
    assert runtime.max_active_calls == 1
    assert runtime.calls == [
        (1, NativeTool.FILES_SEARCH.value),
        (1, NativeTool.FILES_READ.value),
    ]
    await transport.close()


@pytest.mark.asyncio
async def test_sdk_child_crash_resets_and_reconnects_before_next_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _FakeRuntime()
    runtime.crash_once = True
    transport = _transport(runtime, monkeypatch)
    spec = _spec(tmp_path)

    with pytest.raises(McpTransportError) as crashed:
        await transport.call(
            spec,
            NativeTool.FILES_SEARCH,
            {},
            OperationControls(timeout_seconds=1),
        )
    assert crashed.value.kind is TransportFailureKind.CRASH
    assert crashed.value.request_started

    recovered = await transport.call(
        spec,
        NativeTool.FILES_READ,
        {},
        OperationControls(timeout_seconds=1),
    )
    assert recovered.payload["ok"] is True
    assert runtime.spawns == 2
    assert runtime.initialize_calls == [1, 2]
    assert runtime.list_calls == [1, 2]
    _assert_same_owner_task(runtime, 1)
    await transport.close()
    _assert_same_owner_task(runtime, 2)


@pytest.mark.asyncio
async def test_sdk_timeout_resets_dispatched_session_and_reconnects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _FakeRuntime()
    runtime.blocked_generations.add(1)
    transport = _transport(runtime, monkeypatch)
    spec = _spec(tmp_path)

    with pytest.raises(McpTransportError) as timed_out:
        await transport.call(
            spec,
            NativeTool.FILES_SEARCH,
            {},
            OperationControls(timeout_seconds=0.02),
        )
    assert timed_out.value.kind is TransportFailureKind.TIMEOUT
    assert timed_out.value.request_started
    _assert_same_owner_task(runtime, 1)

    runtime.blocked_generations.clear()
    recovered = await transport.call(
        spec,
        NativeTool.FILES_READ,
        {},
        OperationControls(timeout_seconds=1),
    )
    assert recovered.payload["ok"] is True
    assert runtime.spawns == 2
    await transport.close()


@pytest.mark.asyncio
async def test_sdk_cancellation_resets_dispatched_session_and_reconnects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _FakeRuntime()
    runtime.blocked_generations.add(1)
    transport = _transport(runtime, monkeypatch)
    spec = _spec(tmp_path)
    cancellation = _Cancellation()

    pending = asyncio.create_task(
        transport.call(
            spec,
            NativeTool.FILES_SEARCH,
            {},
            OperationControls(timeout_seconds=1, cancellation=cancellation),
        )
    )
    await runtime.call_started.wait()
    cancellation.cancelled = True
    with pytest.raises(McpTransportError) as cancelled:
        await pending
    assert cancelled.value.kind is TransportFailureKind.CANCELLED
    assert cancelled.value.request_started
    _assert_same_owner_task(runtime, 1)

    runtime.blocked_generations.clear()
    recovered = await transport.call(
        spec,
        NativeTool.FILES_READ,
        {},
        OperationControls(timeout_seconds=1),
    )
    assert recovered.payload["ok"] is True
    assert runtime.spawns == 2
    await transport.close()


@pytest.mark.asyncio
async def test_sdk_close_tears_down_idle_owner_and_rejects_future_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _FakeRuntime()
    transport = _transport(runtime, monkeypatch)
    spec = _spec(tmp_path)

    await transport.list_tools(spec, OperationControls(timeout_seconds=1))
    await transport.close()
    await transport.close()

    assert runtime.spawns == 1
    _assert_same_owner_task(runtime, 1)
    with pytest.raises(McpTransportError) as closed:
        await transport.list_tools(spec, OperationControls(timeout_seconds=1))
    assert closed.value.kind is TransportFailureKind.CLOSED


@pytest.mark.asyncio
async def test_onec_tools_search_read_sequence_reuses_production_sdk_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _FakeRuntime()
    transport = _transport(runtime, monkeypatch)
    adapter = OneCMcpTools(_settings(tmp_path), transport=transport)

    search = await adapter.search_code("Procedure")
    read = await adapter.read_text(SourcePath("module.bsl"))

    assert search.status is OperationStatus.SUCCEEDED
    assert search.value and search.value[0].path == SourcePath("module.bsl")
    assert read.status is OperationStatus.SUCCEEDED
    assert read.value is not None and read.value.content == "Procedure Test()"
    assert runtime.spawns == 1
    assert runtime.initialize_calls == [1]
    assert runtime.list_calls == [1]
    assert runtime.calls == [
        (1, NativeTool.FILES_SEARCH.value),
        (1, NativeTool.FILES_READ.value),
    ]

    await adapter.close()
    _assert_same_owner_task(runtime, 1)


@pytest.mark.asyncio
async def test_sdk_startup_failure_reconnects_on_next_operation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _FakeRuntime()
    transport = SdkStdioTransport()
    attempts = 0

    def load_sdk() -> tuple[object, object]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise McpTransportError(
                TransportFailureKind.STARTUP,
                "synthetic startup failure",
            )
        return runtime.modules()

    monkeypatch.setattr(transport, "_load_sdk", load_sdk)
    spec = _spec(tmp_path)

    with pytest.raises(McpTransportError) as startup:
        await transport.list_tools(spec, OperationControls(timeout_seconds=1))
    assert startup.value.kind is TransportFailureKind.STARTUP

    tools = await transport.list_tools(spec, OperationControls(timeout_seconds=1))
    assert tools == frozenset({NativeTool.FILES_SEARCH, NativeTool.FILES_READ})
    assert attempts == 2
    assert runtime.spawns == 1
    await transport.close()


@pytest.mark.asyncio
async def test_devnull_persistent_session_does_not_expose_provider_tool_error_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _FakeRuntime()
    runtime.tool_error_once = True
    transport = DevNullStdioTransport()
    monkeypatch.setattr(transport, "_load_sdk", runtime.modules)
    spec = _spec(tmp_path)

    with pytest.raises(McpTransportError) as failed:
        await transport.call(
            spec,
            NativeTool.FILES_SEARCH,
            {},
            OperationControls(timeout_seconds=1),
        )
    assert failed.value.kind is TransportFailureKind.PROTOCOL
    assert failed.value.request_started
    assert failed.value.stderr_excerpt == ""
    await transport.close()
