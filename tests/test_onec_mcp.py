from __future__ import annotations

import json
import os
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
    SdkStdioTransport,
    TransportFailureKind,
    _tool_error_diagnostic_code,
)
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    MutationState,
    OperationControls,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
    SourcePath,
)


class FakeTransport:
    def __init__(self) -> None:
        self.tools: dict[NativeServer, frozenset[NativeTool]] = {
            NativeServer.FILES: frozenset({NativeTool.FILES_SEARCH, NativeTool.FILES_READ}),
            NativeServer.DUMP: frozenset({NativeTool.DUMP_OBJECTS}),
            NativeServer.LOAD: frozenset({NativeTool.LOAD_OBJECTS}),
        }
        self.replies: dict[NativeTool, NativeReply] = {}
        self.errors: dict[NativeTool, McpTransportError] = {}
        self.calls: list[tuple[McpServerSpec, NativeTool, Mapping[str, object]]] = []
        self.closed = 0

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        del controls
        return self.tools.get(server.server, frozenset())

    async def call(
        self,
        server: McpServerSpec,
        tool: NativeTool,
        arguments: Mapping[str, object],
        controls: OperationControls,
    ) -> NativeReply:
        del controls
        self.calls.append((server, tool, dict(arguments)))
        if tool in self.errors:
            raise self.errors[tool]
        return self.replies[tool]

    async def close(self) -> None:
        self.closed += 1


def _settings(tmp_path: Path, *, mutation: bool = False) -> OneCMcpSettings:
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
        "a838104bd9ed0083892fc5519d09662b821edeff\n", encoding="utf-8"
    )
    source = tmp_path / "source"
    workspace = tmp_path / "workspace"
    source.mkdir()
    workspace.mkdir()
    onec: Path | None = None
    infobase: Path | None = None
    if mutation:
        onec = tmp_path / "1cv8.exe"
        onec.write_bytes(b"fixture")
        infobase = tmp_path / "test-infobase"
        infobase.mkdir()
    return OneCMcpSettings(
        upstream_root=upstream,
        python_executable=Path(sys.executable).resolve(),
        source_root=source,
        workspace_root=workspace,
        evidence_root=tmp_path / "evidence",
        onec_executable=onec,
        disposable_test_infobase=infobase,
    )


def _scope(target: ConfigurationTarget) -> OperationScope:
    return OperationScope.partial((ResourceRef.from_target(target),))


def test_manifest_exposes_only_audited_read_capabilities_without_test_gate(
    tmp_path: Path,
) -> None:
    adapter = OneCMcpTools(_settings(tmp_path), transport=FakeTransport())
    manifest = adapter.capabilities()

    assert manifest.require(CapabilityName.SEARCH_CODE).available
    assert manifest.require(CapabilityName.READ_TEXT).available
    for name in (CapabilityName.DUMP_OBJECTS, CapabilityName.LOAD_CHANGES):
        item = manifest.get(name)
        assert item is not None and not item.available
        assert "disposable TEST" in (item.unavailable_reason or "")
    assert not manifest.get(CapabilityName.WRITE_TEXT).available  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_search_and_read_map_only_fixed_native_tools_and_hide_secret_environment(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    (settings.source_root / "module.bsl").write_text(
        "Procedure Test()\nEndProcedure", encoding="utf-8"
    )
    fake = FakeTransport()
    fake.replies[NativeTool.FILES_SEARCH] = NativeReply(
        {
            "ok": True,
            "count": 1,
            "hits": [{"rel": "module.bsl", "line": 1, "text": "Procedure Test()"}],
        },
        0.1,
    )
    fake.replies[NativeTool.FILES_READ] = NativeReply(
        {"ok": True, "path": "ignored-native-path", "content": "Procedure Test()"},
        0.1,
    )
    adapter = OneCMcpTools(
        settings,
        transport=fake,
        environ={"PATH": os.environ.get("PATH", ""), "SECRET_TOKEN": "must-not-leak"},
    )

    search = await adapter.search_code("Procedure")
    read = await adapter.read_text(SourcePath("module.bsl"))

    assert search.status is OperationStatus.SUCCEEDED
    assert search.value and search.value[0].path == SourcePath("module.bsl")
    assert read.status is OperationStatus.SUCCEEDED
    assert read.value is not None and read.value.content == "Procedure Test()"
    assert [call[1] for call in fake.calls] == [NativeTool.FILES_SEARCH, NativeTool.FILES_READ]
    search_args = fake.calls[0][2]
    assert search_args == {
        "pattern": "Procedure",
        "glob": "*.{bsl,xml,mdo}",
        "max_results": 50,
        "case_insensitive": True,
    }
    env = dict(fake.calls[0][0].environment)
    assert "SECRET_TOKEN" not in env
    assert env["MCP_TRANSPORT"] == "stdio"
    assert Path(env["PYTHONPATH"].split(os.pathsep)[0]) == (
        settings.upstream_root / "packages/shared"
    )


@pytest.mark.asyncio
async def test_read_rejects_existing_symlink_escape_before_transport(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.bsl").write_text("secret", encoding="utf-8")
    link = settings.source_root / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable in this test environment")
    fake = FakeTransport()
    adapter = OneCMcpTools(settings, transport=fake)

    result = await adapter.read_text(SourcePath("link/secret.bsl"))

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None and result.failure.kind is FailureKind.INVALID_INPUT
    assert fake.calls == []


@pytest.mark.asyncio
async def test_probe_removes_semantic_capability_when_pinned_server_lacks_mapped_tool(
    tmp_path: Path,
) -> None:
    fake = FakeTransport()
    fake.tools[NativeServer.FILES] = frozenset({NativeTool.FILES_READ})
    adapter = OneCMcpTools(_settings(tmp_path), transport=fake)

    manifest = await adapter.probe_capabilities()

    search = manifest.get(CapabilityName.SEARCH_CODE)
    read = manifest.get(CapabilityName.READ_TEXT)
    assert search is not None and not search.available
    assert read is not None and read.available


@pytest.mark.asyncio
async def test_dump_and_load_use_fixed_test_only_native_arguments_and_semantic_evidence(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, mutation=True)
    target = ConfigurationTarget("Catalog", "Items")
    scope = _scope(target)
    dumped = settings.workspace_root / "Catalogs" / "Items" / "Ext" / "ManagerModule.bsl"
    dumped.parent.mkdir(parents=True)
    dumped.write_text("Procedure Test()\nEndProcedure", encoding="utf-8")
    fake = FakeTransport()
    fake.replies[NativeTool.DUMP_OBJECTS] = NativeReply(
        {"ok": True, "dumpedPaths": [str(dumped)], "ib": "must-not-persist"},
        0.2,
    )
    fake.replies[NativeTool.LOAD_OBJECTS] = NativeReply(
        {
            "ok": True,
            "step": "done",
            "exitCode": 0,
            "ib": "private-infobase",
            "password": "super-secret",
        },
        0.3,
    )
    adapter = OneCMcpTools(settings, transport=fake)

    dump = await adapter.dump_objects((target,), scope)
    load = await adapter.load_changes((SourcePath("Catalogs/Items/Ext/ManagerModule.bsl"),), scope)

    assert dump.status is OperationStatus.SUCCEEDED
    assert dump.value == (SourcePath("Catalogs/Items/Ext/ManagerModule.bsl"),)
    assert load.status is OperationStatus.SUCCEEDED
    dump_args = fake.calls[0][2]
    assert dump_args["merge_into_repo"] is False
    assert dump_args["target"] == "dev"
    assert dump_args["manage_session"] is False
    load_args = fake.calls[1][2]
    assert load_args["confirm"] is True
    assert load_args["target"] == "dev"
    assert load_args["manage_session"] is False
    assert load_args["restart_even_on_fail"] is False
    assert load.evidence
    artifact = Path(load.evidence[0].location)
    stored = json.loads(artifact.read_text(encoding="utf-8"))
    assert stored["ok"] is True and stored["exitCode"] == 0
    assert "ib" not in stored and "password" not in stored


@pytest.mark.asyncio
async def test_native_dump_failure_preserves_unknown_state_and_exposes_safe_subtype(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, mutation=True)
    target = ConfigurationTarget("Catalog", "Items")
    scope = _scope(target)
    fake = FakeTransport()
    fake.replies[NativeTool.DUMP_OBJECTS] = NativeReply(
        {
            "ok": False,
            "step": "fix_forms_incomplete",
            "message": "native dump rejected incomplete forms",
            "missingForms": ["private/path/that/must/not/be/a/code"],
        },
        0.2,
    )
    adapter = OneCMcpTools(settings, transport=fake)

    result = await adapter.dump_objects((target,), scope)

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None
    assert result.failure.kind is FailureKind.UNKNOWN_STATE
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert result.failure.mutation_state is MutationState.UNKNOWN
    assert tuple(item.code for item in result.diagnostics) == (
        "mcp.native.forms-incomplete",
        "onec_mcp.safety_signal",
    )
    assert "private/path" not in repr(result.diagnostics)


@pytest.mark.asyncio
async def test_dispatched_mutating_timeout_becomes_unknown_not_safe_retry(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, mutation=True)
    target = ConfigurationTarget("Catalog", "Items")
    scope = _scope(target)
    path = settings.workspace_root / "Catalogs" / "Items.xml"
    path.parent.mkdir(parents=True)
    path.write_text("<xml />", encoding="utf-8")
    fake = FakeTransport()
    fake.errors[NativeTool.LOAD_OBJECTS] = McpTransportError(
        TransportFailureKind.TIMEOUT,
        "timed out after dispatch",
        request_started=True,
    )
    adapter = OneCMcpTools(settings, transport=fake)

    result = await adapter.load_changes((SourcePath("Catalogs/Items.xml"),), scope)

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None
    assert result.failure.kind is FailureKind.UNKNOWN_STATE
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert result.failure.mutation_state is MutationState.UNKNOWN


@pytest.mark.asyncio
async def test_readonly_timeout_remains_typed_non_mutating_failure(tmp_path: Path) -> None:
    fake = FakeTransport()
    fake.errors[NativeTool.FILES_SEARCH] = McpTransportError(
        TransportFailureKind.TIMEOUT,
        "read timeout",
        request_started=True,
    )
    adapter = OneCMcpTools(_settings(tmp_path), transport=fake)

    result = await adapter.search_code("Catalog")

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.TIMEOUT
    assert result.failure.mutation_state is MutationState.NOT_MUTATED


@pytest.mark.asyncio
async def test_close_is_delegated_and_sdk_rejects_cross_server_tool_before_spawn(
    tmp_path: Path,
) -> None:
    fake = FakeTransport()
    adapter = OneCMcpTools(_settings(tmp_path), transport=fake)
    await adapter.close()
    assert fake.closed == 1

    settings = _settings(tmp_path / "second", mutation=True)
    spec = McpServerSpec(
        NativeServer.DUMP,
        settings.python_executable,
        settings.upstream_root / "packages/mcp-1c-dump/server.py",
        settings.upstream_root,
        (),
    )
    transport = SdkStdioTransport()
    with pytest.raises(McpTransportError) as captured:
        await transport.call(
            spec,
            NativeTool.FILES_READ,
            {},
            OperationControls(timeout_seconds=1),
        )
    assert captured.value.kind is TransportFailureKind.MISSING_TOOL


def test_tool_level_error_classifies_only_allowlisted_native_steps() -> None:
    assert (
        _tool_error_diagnostic_code(
            'Error executing dump_objects: {"ok":false,"step":"fix_forms_incomplete",'
            '"missingForms":["private/path"]}'
        )
        == "mcp.native.forms-incomplete"
    )
    assert (
        _tool_error_diagnostic_code(
            "native MCP operation reported failure; step=require_storage_for_work; count=1"
        )
        == "mcp.native.storage-required"
    )
    assert _tool_error_diagnostic_code('{"ok":false,"step":"private-secret"}') is None
    assert (
        _tool_error_diagnostic_code("Error executing tool: TimeoutExpired")
        == "mcp.native.exception-timeout"
    )
