from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import ClassVar

import pytest

from integrations._workspace_change_token import file_change_token as native_file_change_token
from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools
from integrations.onec_mcp import indexed_transport as indexed_transport_module
from integrations.onec_mcp import metadata_adapter as metadata_adapter_module
from integrations.onec_mcp import native_prefilter_transport as native_prefilter_module
from integrations.onec_mcp import safe_adapter as safe_adapter_module
from integrations.onec_mcp.transport import McpServerSpec, NativeReply, NativeTool
from tests.realistic import source_search_warmup as warmup_module
from tools.onec import OperationControls, OperationStatus


class _NoSearchTransport:
    async def list_tools(
        self,
        spec: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        del spec, controls
        raise AssertionError("indexed source search must not start MCP")

    async def call(
        self,
        spec: McpServerSpec,
        tool: NativeTool,
        arguments: Mapping[str, object],
        controls: OperationControls,
    ) -> NativeReply:
        del spec, tool, arguments, controls
        raise AssertionError("indexed source search must not call MCP")

    async def close(self) -> None:
        return None


class _FakeSourceChangeMonitor:
    instances: ClassVar[list[_FakeSourceChangeMonitor]] = []

    def __init__(self, source_root: Path, on_change: Callable[[], None]) -> None:
        self.source_root = source_root
        self._on_change = on_change
        self.closed = False
        self.instances.append(self)

    @property
    def failed(self) -> bool:
        return False

    def emit(self) -> None:
        self._on_change()

    def close(self) -> None:
        self.closed = True


def test_slow_cold_size_probe_selects_live_scan_without_full_walk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "Module.bsl").write_text("// Needle\n", encoding="utf-8")
    cache = tmp_path / "cache"
    index = indexed_transport_module._FastInitialSourceSearchIndex(
        source,
        cache,
        "a" * 64,
    )

    monkeypatch.setattr(indexed_transport_module, "_COLD_LIVE_SCAN_FILE_THRESHOLD", 2048)
    monkeypatch.setattr(indexed_transport_module, "_COLD_LIVE_SCAN_PROBE_SECONDS", 0.0)

    assert index.cold_live_scan_required()
    assert not cache.exists()


def test_incomplete_cold_cache_readiness_never_initializes_fts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "Module.bsl").write_text("// Needle\n", encoding="utf-8")
    cache = tmp_path / "cache"
    index = indexed_transport_module._FastInitialSourceSearchIndex(
        source,
        cache,
        "b" * 64,
    )

    connection = index._open()
    connection.close()

    def unexpected_open() -> object:
        raise AssertionError("cache readiness must not initialize schema or FTS")

    monkeypatch.setattr(index, "_open", unexpected_open)
    monkeypatch.setattr(indexed_transport_module, "_COLD_LIVE_SCAN_PROBE_SECONDS", 0.0)

    assert not index._persistent_cache_ready()
    assert index.cold_live_scan_required()


def test_completed_cache_readiness_uses_marker_without_opening_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "Module.bsl").write_text("// Needle\n", encoding="utf-8")
    cache = tmp_path / "cache"
    revision = "c" * 64
    index = indexed_transport_module._FastInitialSourceSearchIndex(source, cache, revision)

    refresh = index.refresh()
    assert refresh.performed
    assert index._ready_path.is_file()

    reopened = indexed_transport_module._FastInitialSourceSearchIndex(source, cache, revision)

    def unexpected_open() -> object:
        raise AssertionError("cache readiness must be marker-only")

    monkeypatch.setattr(reopened, "_open", unexpected_open)

    assert reopened._persistent_cache_ready()
    assert not reopened.cold_live_scan_required()


def test_parallel_cold_live_scan_preserves_lexical_result_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    for relative, text in (
        ("A/Module.bsl", "Needle first\nNeedle second\n"),
        ("B/Module.bsl", "Needle third\n"),
        ("C/Module.bsl", "Needle fourth\n"),
    ):
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    index = indexed_transport_module._FastInitialSourceSearchIndex(
        source,
        tmp_path / "cache",
        "d" * 64,
    )
    monkeypatch.setattr(indexed_transport_module, "_COLD_LIVE_SCAN_FILE_THRESHOLD", 2)
    monkeypatch.setattr(indexed_transport_module, "_COLD_LIVE_SCAN_BATCH_FILES", 3)

    result = index.search("Needle", max_results=2, case_insensitive=False)

    assert [(match.path.value, match.line) for match in result.matches] == [
        ("A/Module.bsl", 1),
        ("A/Module.bsl", 2),
    ]
    assert not result.refresh.performed


@pytest.mark.asyncio
async def test_large_cold_product_index_prebuilds_persistent_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    first = source / "A" / "Module.bsl"
    second = source / "B" / "Module.bsl"
    third = source / "C" / "Module.bsl"
    for path, text in (
        (first, "// ColdNeedle\n"),
        (second, "// Other\n"),
        (third, "// Tail\n"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    index_root = tmp_path / "index-temp"
    _FakeSourceChangeMonitor.instances.clear()
    monkeypatch.setattr(metadata_adapter_module, "SdkStdioTransport", _NoSearchTransport)
    monkeypatch.setattr(metadata_adapter_module, "_source_index_root", lambda: index_root)
    monkeypatch.setattr(
        native_prefilter_module,
        "SourceTreeChangeMonitor",
        _FakeSourceChangeMonitor,
    )
    monkeypatch.setattr(
        safe_adapter_module,
        "_runtime_materialization_reason",
        lambda _root: None,
    )
    monkeypatch.setattr(indexed_transport_module, "_COLD_LIVE_SCAN_FILE_THRESHOLD", 2)

    evidence = tmp_path / "evidence" / "mcp"
    evidence.mkdir(parents=True)
    revision = "e" * 64
    tools = OneCMcpTools(
        OneCMcpSettings(
            upstream_root=tmp_path / "mcp",
            python_executable=tmp_path / "python.exe",
            source_root=source,
            workspace_root=source,
            evidence_root=evidence,
        ),
        source_revision=revision,
    )
    vars(tools)["_materialization_reason"] = None

    reopened = indexed_transport_module._FastInitialSourceSearchIndex(
        source,
        index_root,
        revision,
    )
    assert reopened._persistent_cache_ready()

    result = await tools.search_code("ColdNeedle")

    assert result.status is OperationStatus.SUCCEEDED
    assert result.value is not None
    assert [item.path.value for item in result.value] == ["A/Module.bsl"]
    assert len(_FakeSourceChangeMonitor.instances) == 1
    monitor = _FakeSourceChangeMonitor.instances[0]
    await tools.close()
    assert monitor.closed


@pytest.mark.asyncio
async def test_large_cold_warmup_builds_persistent_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    for name in ("A", "B", "C"):
        module = source / name / "Module.bsl"
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text(f"// {name}\n", encoding="utf-8")

    index_root = tmp_path / "index-temp"
    revision = "f" * 64
    monkeypatch.setattr(indexed_transport_module, "_COLD_LIVE_SCAN_FILE_THRESHOLD", 2)
    monkeypatch.setattr(warmup_module, "_source_index_root", lambda: index_root)

    result = await warmup_module.warm_realistic_source_search(
        source,
        revision,
        timeout_seconds=2.0,
    )

    expected_bytes = sum((source / name / "Module.bsl").stat().st_size for name in ("A", "B", "C"))
    assert result.performed
    assert result.files == 3
    assert result.added == 3
    assert result.changed == 0
    assert result.bytes_read == expected_bytes
    reopened = indexed_transport_module._FastInitialSourceSearchIndex(
        source,
        index_root,
        revision,
    )
    assert reopened._persistent_cache_ready()


@pytest.mark.asyncio
async def test_product_index_detects_external_same_metadata_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    module = source / "CommonModules" / "Shared" / "Ext" / "Module.bsl"
    module.parent.mkdir(parents=True)
    module.write_text("// OldNeedle\n", encoding="utf-8")

    _FakeSourceChangeMonitor.instances.clear()
    monkeypatch.setattr(metadata_adapter_module, "SdkStdioTransport", _NoSearchTransport)
    monkeypatch.setattr(
        metadata_adapter_module,
        "_source_index_root",
        lambda: tmp_path / "index-temp",
    )
    monkeypatch.setattr(
        native_prefilter_module,
        "SourceTreeChangeMonitor",
        _FakeSourceChangeMonitor,
    )
    monkeypatch.setattr(
        safe_adapter_module,
        "_runtime_materialization_reason",
        lambda _root: None,
    )
    evidence = tmp_path / "evidence" / "mcp"
    evidence.mkdir(parents=True)
    tools = OneCMcpTools(
        OneCMcpSettings(
            upstream_root=tmp_path / "mcp",
            python_executable=tmp_path / "python.exe",
            source_root=source,
            workspace_root=source,
            evidence_root=evidence,
        ),
        source_revision="g" * 64,
    )
    vars(tools)["_materialization_reason"] = None
    assert len(_FakeSourceChangeMonitor.instances) == 1
    monitor = _FakeSourceChangeMonitor.instances[0]

    def unexpected_change_token(_path: Path, _info: os.stat_result) -> int:
        raise AssertionError("stable prepared search must not open every file for ChangeTime")

    monkeypatch.setattr(
        indexed_transport_module,
        "file_change_token",
        unexpected_change_token,
    )
    first = await tools.search_code("OldNeedle")
    assert first.status is OperationStatus.SUCCEEDED
    assert first.value is not None
    assert len(first.value) == 1

    before = module.stat()
    module.write_text("// NewNeedle\n", encoding="utf-8")
    os.utime(module, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = module.stat()
    assert after.st_size == before.st_size
    assert after.st_mtime_ns == before.st_mtime_ns

    monkeypatch.setattr(
        indexed_transport_module,
        "file_change_token",
        native_file_change_token,
    )
    monitor.emit()
    refreshed = await tools.search_code("NewNeedle")
    assert refreshed.status is OperationStatus.SUCCEEDED
    assert refreshed.value is not None
    assert len(refreshed.value) == 1
    await tools.close()
    assert monitor.closed
