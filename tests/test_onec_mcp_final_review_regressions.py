from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

import integrations.onec_mcp.adapter as adapter_module
from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools
from integrations.onec_mcp.transport import (
    McpServerSpec,
    McpTransportError,
    NativeReply,
    NativeServer,
    NativeTool,
)
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    OperationControls,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
    SourcePath,
)


class _FakeTransport:
    def __init__(self) -> None:
        self.tools: dict[NativeServer, frozenset[NativeTool]] = {
            NativeServer.FILES: frozenset({NativeTool.FILES_SEARCH, NativeTool.FILES_READ}),
            NativeServer.DUMP: frozenset({NativeTool.DUMP_OBJECTS}),
            NativeServer.LOAD: frozenset({NativeTool.LOAD_OBJECTS}),
        }
        self.replies: dict[NativeTool, NativeReply] = {}
        self.calls: list[NativeTool] = []
        self.probe_controls: list[OperationControls] = []

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        self.probe_controls.append(controls)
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
        return self.replies[tool]

    async def close(self) -> None:
        return None


def _settings(tmp_path: Path) -> OneCMcpSettings:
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
    source.mkdir(parents=True, exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"fixture")
    infobase = tmp_path / "test-infobase"
    infobase.mkdir()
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


def _write_catalog_source(settings: OneCMcpSettings, relative: str = "Catalogs/Items.xml") -> None:
    path = settings.workspace_root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("<xml />", encoding="utf-8")


@pytest.mark.asyncio
async def test_long_lived_adapter_revalidates_mutation_paths_before_dispatch(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    _write_catalog_source(settings)
    fake = _FakeTransport()
    adapter = OneCMcpTools(settings, transport=fake)
    assert adapter.capabilities().require(CapabilityName.LOAD_CHANGES).available

    assert settings.disposable_test_infobase is not None
    original = settings.disposable_test_infobase
    original.rmdir()
    outside = tmp_path / "outside-infobase"
    outside.mkdir()
    try:
        original.symlink_to(outside, target_is_directory=True)
    except (NotImplementedError, OSError):
        pytest.skip("symlink creation is unavailable on this runner")

    with pytest.raises(McpTransportError):
        adapter._server_spec(NativeServer.LOAD)
    result = await adapter.load_changes((SourcePath("Catalogs/Items.xml"),), _scope())

    assert result.status is OperationStatus.UNAVAILABLE
    assert fake.calls == []


@pytest.mark.asyncio
async def test_load_path_requires_exact_pinned_object_directory(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_catalog_source(settings, "CatalogBackup/Items.xml")
    fake = _FakeTransport()
    adapter = OneCMcpTools(settings, transport=fake)

    result = await adapter.load_changes((SourcePath("CatalogBackup/Items.xml"),), _scope())

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None and result.failure.kind is FailureKind.INVALID_INPUT
    assert fake.calls == []


@pytest.mark.asyncio
async def test_dump_success_requires_existing_real_workspace_files(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    fake = _FakeTransport()
    fake.replies[NativeTool.DUMP_OBJECTS] = NativeReply(
        {"ok": True, "dumpedPaths": ["Catalogs/Items.xml"]},
        0.01,
    )
    adapter = OneCMcpTools(settings, transport=fake)
    target = ConfigurationTarget("Catalog", "Items")

    result = await adapter.dump_objects((target,), _scope())

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None and result.failure.kind is FailureKind.UNKNOWN_STATE
    assert not result.succeeded


@pytest.mark.asyncio
async def test_load_success_with_nonzero_exit_code_requires_reconciliation(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_catalog_source(settings)
    fake = _FakeTransport()
    fake.replies[NativeTool.LOAD_OBJECTS] = NativeReply(
        {"ok": True, "exitCode": 1, "storageOffline": False},
        0.01,
    )
    adapter = OneCMcpTools(settings, transport=fake)

    result = await adapter.load_changes((SourcePath("Catalogs/Items.xml"),), _scope())

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None and result.failure.kind is FailureKind.UNKNOWN_STATE
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION


@pytest.mark.asyncio
async def test_deterministic_protocol_failure_is_not_safe_to_retry(tmp_path: Path) -> None:
    fake = _FakeTransport()
    fake.replies[NativeTool.FILES_SEARCH] = NativeReply(
        {"ok": True, "hits": [{"rel": "../outside.bsl", "line": 1, "text": "bad"}]},
        0.01,
    )
    adapter = OneCMcpTools(_settings(tmp_path), transport=fake)

    result = await adapter.search_code("bad")

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None and result.failure.kind is FailureKind.INTERNAL
    assert result.failure.retryability is Retryability.NEVER


@pytest.mark.asyncio
async def test_probe_uses_adapter_mapping_as_single_source_of_truth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeTransport()
    fake.tools[NativeServer.FILES] = frozenset({NativeTool.FILES_READ})
    original = adapter_module._native_for_capability

    def remapped(capability: CapabilityName) -> tuple[NativeServer, NativeTool] | None:
        if capability is CapabilityName.SEARCH_CODE:
            return NativeServer.FILES, NativeTool.FILES_READ
        return original(capability)

    monkeypatch.setattr(adapter_module, "_native_for_capability", remapped)
    adapter = OneCMcpTools(_settings(tmp_path), transport=fake)

    manifest = await adapter.probe_capabilities()

    assert manifest.require(CapabilityName.SEARCH_CODE).available


@pytest.mark.asyncio
async def test_probe_servers_share_one_absolute_timeout_budget(tmp_path: Path) -> None:
    fake = _FakeTransport()
    adapter = OneCMcpTools(_settings(tmp_path), transport=fake)

    await adapter.probe_capabilities(OperationControls(timeout_seconds=5))

    assert len(fake.probe_controls) == 3
    deadlines = {item.deadline for item in fake.probe_controls}
    assert len(deadlines) == 1
    assert None not in deadlines
    assert all(item.timeout_seconds is None for item in fake.probe_controls)
