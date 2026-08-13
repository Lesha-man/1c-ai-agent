from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools
from integrations.onec_mcp.transport import (
    McpServerSpec,
    McpTransportError,
    NativeReply,
    NativeServer,
    NativeTool,
    TransportFailureKind,
)
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    OperationControls,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)


class _FakeTransport:
    def __init__(self) -> None:
        self.tools: dict[NativeServer, frozenset[NativeTool]] = {
            NativeServer.FILES: frozenset({NativeTool.FILES_SEARCH, NativeTool.FILES_READ}),
            NativeServer.DUMP: frozenset({NativeTool.DUMP_OBJECTS}),
            NativeServer.LOAD: frozenset({NativeTool.LOAD_OBJECTS}),
        }
        self.list_errors: dict[NativeServer, McpTransportError] = {}
        self.call_errors: dict[NativeTool, McpTransportError] = {}
        self.replies: dict[NativeTool, NativeReply] = {}
        self.calls: list[NativeTool] = []

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        del controls
        error = self.list_errors.get(server.server)
        if error is not None:
            raise error
        return self.tools.get(server.server, frozenset())

    async def call(
        self,
        server: McpServerSpec,
        tool: NativeTool,
        arguments: Mapping[str, object],
        controls: OperationControls,
    ) -> NativeReply:
        del server, arguments, controls
        self.calls.append(tool)
        error = self.call_errors.get(tool)
        if error is not None:
            raise error
        return self.replies[tool]

    async def close(self) -> None:
        return None


def _settings(tmp_path: Path, *, infobase: Path | None = None) -> OneCMcpSettings:
    upstream = tmp_path / "vendor" / "1C_mcp"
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
    source.mkdir(exist_ok=True)
    workspace.mkdir(exist_ok=True)
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"fixture")
    if infobase is None:
        infobase = tmp_path / "test-infobase"
        infobase.mkdir(exist_ok=True)
    return OneCMcpSettings(
        upstream_root=upstream,
        python_executable=Path(sys.executable).resolve(),
        source_root=source,
        workspace_root=workspace,
        evidence_root=tmp_path / "evidence",
        onec_executable=executable,
        disposable_test_infobase=infobase,
    )


def _scope(object_type: str = "Catalog", name: str = "Items") -> OperationScope:
    target = ConfigurationTarget(object_type, name)
    return OperationScope.partial((ResourceRef.from_target(target),))


@pytest.mark.asyncio
async def test_invalid_native_search_path_is_a_typed_protocol_failure(tmp_path: Path) -> None:
    fake = _FakeTransport()
    fake.replies[NativeTool.FILES_SEARCH] = NativeReply(
        {"ok": True, "hits": [{"rel": "../outside.bsl", "line": 1, "text": "bad"}]},
        0.01,
    )
    adapter = OneCMcpTools(_settings(tmp_path), transport=fake)

    result = await adapter.search_code("bad")

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None and result.failure.kind is FailureKind.INTERNAL


@pytest.mark.asyncio
async def test_truncated_native_read_is_not_reported_as_complete(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    (settings.source_root / "module.bsl").write_text("Procedure Test()\n", encoding="utf-8")
    fake = _FakeTransport()
    fake.replies[NativeTool.FILES_READ] = NativeReply(
        {"ok": True, "content": "Procedure", "truncated": True},
        0.01,
    )
    adapter = OneCMcpTools(settings, transport=fake)

    result = await adapter.read_text(SourcePath("module.bsl"))

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None and result.failure.kind is FailureKind.INTERNAL


@pytest.mark.asyncio
async def test_load_rejects_missing_and_out_of_scope_paths_before_dispatch(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    fake = _FakeTransport()
    adapter = OneCMcpTools(settings, transport=fake)
    scope = _scope()

    missing = await adapter.load_changes((SourcePath("Catalogs/Items.xml"),), scope)
    assert missing.status is OperationStatus.FAILED
    assert missing.failure is not None and missing.failure.kind is FailureKind.INVALID_INPUT
    assert fake.calls == []

    wrong = settings.workspace_root / "Catalogs" / "Other.xml"
    wrong.parent.mkdir(parents=True)
    wrong.write_text("<xml />", encoding="utf-8")
    mismatched = await adapter.load_changes((SourcePath("Catalogs/Other.xml"),), scope)
    assert mismatched.status is OperationStatus.FAILED
    assert mismatched.failure is not None
    assert mismatched.failure.kind is FailureKind.INVALID_INPUT
    assert fake.calls == []


@pytest.mark.asyncio
async def test_transient_probe_failure_does_not_cache_permanent_absence(tmp_path: Path) -> None:
    fake = _FakeTransport()
    fake.list_errors[NativeServer.FILES] = McpTransportError(
        TransportFailureKind.TIMEOUT,
        "transient provider text",
    )
    adapter = OneCMcpTools(_settings(tmp_path), transport=fake)

    manifest = await adapter.probe_capabilities()
    assert manifest.require(CapabilityName.SEARCH_CODE).available

    fake.call_errors[NativeTool.FILES_SEARCH] = McpTransportError(
        TransportFailureKind.TIMEOUT,
        "raw timeout details",
        request_started=True,
    )
    result = await adapter.search_code("Catalog")
    assert result.status is OperationStatus.FAILED
    assert result.failure is not None and result.failure.kind is FailureKind.TIMEOUT


@pytest.mark.asyncio
async def test_evidence_write_failure_after_native_success_requires_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(tmp_path)
    source = settings.workspace_root / "Catalogs" / "Items.xml"
    source.parent.mkdir(parents=True)
    source.write_text("<xml />", encoding="utf-8")
    fake = _FakeTransport()
    fake.replies[NativeTool.LOAD_OBJECTS] = NativeReply(
        {"ok": True, "step": "done", "exitCode": 0},
        0.02,
    )
    adapter = OneCMcpTools(settings, transport=fake)

    def fail_evidence(_capability: CapabilityName, _payload: Mapping[str, object]) -> object:
        raise OSError("disk full with private path")

    monkeypatch.setattr(adapter, "_write_native_summary", fail_evidence)
    result = await adapter.load_changes((SourcePath("Catalogs/Items.xml"),), _scope())

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None and result.failure.kind is FailureKind.UNKNOWN_STATE
    combined = result.failure.message + " ".join(item.raw_excerpt for item in result.diagnostics)
    assert "private path" not in combined
    assert "exitCode=0" in combined


