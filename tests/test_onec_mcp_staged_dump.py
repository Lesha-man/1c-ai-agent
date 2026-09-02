from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

import integrations.onec_mcp.safe_adapter as safe_adapter_module
from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools
from integrations.onec_mcp.transport import (
    McpServerSpec,
    NativeReply,
    NativeTool,
)
from tools.onec import (
    ConfigurationTarget,
    FailureKind,
    OperationControls,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)


class _StagingTransport:
    def __init__(self, dumped_paths: tuple[str, ...]) -> None:
        self.dumped_paths = dumped_paths
        self.target_dir: Path | None = None

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        del server, controls
        return frozenset({NativeTool.DUMP_OBJECTS})

    async def call(
        self,
        server: McpServerSpec,
        tool: NativeTool,
        arguments: Mapping[str, object],
        controls: OperationControls,
    ) -> NativeReply:
        del server, controls
        assert tool is NativeTool.DUMP_OBJECTS
        target_raw = arguments.get("target_dir")
        assert isinstance(target_raw, str)
        target = Path(target_raw)
        self.target_dir = target
        assert target.is_dir()
        assert tuple(target.iterdir()) == ()
        assert arguments.get("merge_into_repo") is False

        for relative in self.dumped_paths:
            path = target.joinpath(*relative.replace("\\", "/").split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"fixture:{relative}\n", encoding="utf-8")
        for service_name in ("objects.txt", "designer.out", "ConfigDumpInfo.xml"):
            (target / service_name).write_text("service\n", encoding="utf-8")

        return NativeReply(
            {
                "ok": True,
                "dumpedPaths": [
                    *self.dumped_paths,
                    "objects.txt",
                    "designer.out",
                    "ConfigDumpInfo.xml",
                ],
            },
            0.01,
        )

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
    source.mkdir()
    workspace.mkdir()
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"fixture")
    infobase = tmp_path / "infobase"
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


def _scope(target: ConfigurationTarget) -> OperationScope:
    return OperationScope.partial((ResourceRef.from_target(target),))


def _force_real_runtime_path(
    adapter: OneCMcpTools,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Exact pinned-runtime materialization is tested independently. These regressions
    # replace only the external MCP transport boundary while exercising the production
    # real-runtime staging and publication path.
    monkeypatch.setattr(safe_adapter_module, "_runtime_materialization_reason", lambda _root: None)
    monkeypatch.setattr(adapter, "_validate_runtime", True)


@pytest.mark.asyncio
async def test_real_runtime_dump_stages_outside_workspace_and_publishes_only_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(tmp_path)
    transport = _StagingTransport(("Catalogs/Items.xml",))
    adapter = OneCMcpTools(settings, transport=transport)
    _force_real_runtime_path(adapter, monkeypatch)
    target = ConfigurationTarget("Catalog", "Items")

    result = await adapter.dump_objects((target,), _scope(target))

    assert result.succeeded
    assert result.value == (SourcePath("Catalogs/Items.xml"),)
    assert (settings.workspace_root / "Catalogs" / "Items.xml").read_text(encoding="utf-8") == (
        "fixture:Catalogs/Items.xml\n"
    )
    assert not (settings.workspace_root / "objects.txt").exists()
    assert not (settings.workspace_root / "designer.out").exists()
    assert not (settings.workspace_root / "ConfigDumpInfo.xml").exists()
    assert transport.target_dir is not None
    assert transport.target_dir != settings.workspace_root
    assert not transport.target_dir.exists()


@pytest.mark.asyncio
async def test_staged_dump_rejects_source_outside_requested_object_before_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(tmp_path)
    transport = _StagingTransport(("Catalogs/Items.xml", "CommonModules/Unexpected/Ext/Module.bsl"))
    adapter = OneCMcpTools(settings, transport=transport)
    _force_real_runtime_path(adapter, monkeypatch)
    target = ConfigurationTarget("Catalog", "Items")

    result = await adapter.dump_objects((target,), _scope(target))

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None
    assert result.failure.kind is FailureKind.UNKNOWN_STATE
    assert not (settings.workspace_root / "Catalogs" / "Items.xml").exists()
    assert not (settings.workspace_root / "CommonModules").exists()
    assert transport.target_dir is not None
    assert not transport.target_dir.exists()
