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
        self.reply: NativeReply | None = None
        self.error: McpTransportError | None = None
        self.calls: list[McpServerSpec] = []
        self.closed = False

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        del controls
        self.calls.append(server)
        return frozenset({NativeTool.FILES_SEARCH, NativeTool.FILES_READ})

    async def call(
        self,
        server: McpServerSpec,
        tool: NativeTool,
        arguments: Mapping[str, object],
        controls: OperationControls,
    ) -> NativeReply:
        del tool, arguments, controls
        self.calls.append(server)
        if self.error is not None:
            raise self.error
        assert self.reply is not None
        return self.reply

    async def close(self) -> None:
        self.closed = True


def _settings(tmp_path: Path, *, mutation: bool = False) -> OneCMcpSettings:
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


def test_auto_loaded_dotenv_near_upstream_disables_mcp_capabilities(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    (settings.upstream_root.parent / ".env").write_text(
        "PASSWORD=must-not-load\n",
        encoding="utf-8",
    )

    manifest = OneCMcpTools(settings, transport=_FakeTransport()).capabilities()

    search = manifest.get(CapabilityName.SEARCH_CODE)
    assert search is not None and not search.available
    assert ".env" in (search.unavailable_reason or "")


@pytest.mark.asyncio
async def test_server_uses_clean_cwd_and_not_materialized_repository(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    fake = _FakeTransport()
    fake.reply = NativeReply({"ok": True, "count": 0, "hits": []}, 0.01)
    adapter = OneCMcpTools(settings, transport=fake, environ={"PATH": "safe-path"})

    result = await adapter.search_code("Catalog")

    assert result.status is OperationStatus.SUCCEEDED
    assert fake.calls
    spec = fake.calls[0]
    assert spec.cwd == settings.evidence_root / "mcp-runtime-cwd"
    assert spec.cwd != settings.upstream_root
    assert not (spec.cwd / ".env").exists()


@pytest.mark.asyncio
async def test_native_failure_preserves_safety_signal_without_secret_text(tmp_path: Path) -> None:
    settings = _settings(tmp_path, mutation=True)
    source = settings.workspace_root / "Catalogs" / "Items.xml"
    source.parent.mkdir(parents=True)
    source.write_text("<xml />", encoding="utf-8")
    target = ConfigurationTarget("Catalog", "Items")
    scope = OperationScope.partial((ResourceRef.from_target(target),))
    fake = _FakeTransport()
    fake.reply = NativeReply(
        {
            "ok": False,
            "error": "password=super-secret",
            "step": "capture_then_retry",
            "objectsToCapture": ["Catalog.Items"],
        },
        0.02,
        stderr_excerpt="TOKEN=also-secret",
    )
    adapter = OneCMcpTools(settings, transport=fake)

    result = await adapter.load_changes((SourcePath("Catalogs/Items.xml"),), scope)

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None
    assert result.failure.kind is FailureKind.UNKNOWN_STATE
    assert "objectsToCapture" in result.failure.message
    combined = result.failure.message + " ".join(item.raw_excerpt for item in result.diagnostics)
    assert "super-secret" not in combined
    assert "also-secret" not in combined
    assert "password=" not in combined
    assert "TOKEN=" not in combined


@pytest.mark.asyncio
async def test_success_evidence_drops_untrusted_native_text(tmp_path: Path) -> None:
    settings = _settings(tmp_path, mutation=True)
    source = settings.workspace_root / "Catalogs" / "Items.xml"
    source.parent.mkdir(parents=True)
    source.write_text("<xml />", encoding="utf-8")
    target = ConfigurationTarget("Catalog", "Items")
    scope = OperationScope.partial((ResourceRef.from_target(target),))
    fake = _FakeTransport()
    fake.reply = NativeReply(
        {
            "ok": True,
            "step": "done",
            "exitCode": 0,
            "message": "password=super-secret; C:/customer/private/base",
            "warning": "TOKEN=also-secret",
            "error": "SECRET=provider-text",
            "storageError": "C:/customer/storage/path",
            "storageAccessError": "credential=native-secret",
        },
        0.02,
        stderr_excerpt="PASSWORD=stderr-secret",
    )
    adapter = OneCMcpTools(settings, transport=fake)

    result = await adapter.load_changes((SourcePath("Catalogs/Items.xml"),), scope)

    assert result.status is OperationStatus.SUCCEEDED
    assert result.evidence
    payload = Path(result.evidence[0].location).read_text(encoding="utf-8")
    assert '"step":"done"' in payload
    assert '"exitCode":0' in payload
    for secret in (
        "super-secret",
        "customer/private",
        "also-secret",
        "provider-text",
        "customer/storage",
        "native-secret",
        "stderr-secret",
    ):
        assert secret not in payload


@pytest.mark.asyncio
async def test_transport_error_raw_stderr_is_never_exposed(tmp_path: Path) -> None:
    fake = _FakeTransport()
    fake.error = McpTransportError(
        TransportFailureKind.PROTOCOL,
        "provider error included SECRET=value",
        request_started=False,
        stderr_excerpt="PASSWORD=native-secret",
    )
    adapter = OneCMcpTools(_settings(tmp_path), transport=fake)

    result = await adapter.search_code("Catalog")

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert "SECRET=value" not in result.failure.message
    assert all(not item.raw_excerpt for item in result.diagnostics)
