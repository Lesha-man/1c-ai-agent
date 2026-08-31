from __future__ import annotations

import os
import shutil
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools
from integrations.onec_mcp import metadata_adapter as metadata_adapter_module
from integrations.onec_mcp import safe_adapter as safe_adapter_module
from integrations.onec_mcp.source_search_index import (
    PersistentSourceSearchIndex,
    SourceSearchIndexCancelled,
    SourceSearchIndexError,
)
from integrations.onec_mcp.transport import McpServerSpec, NativeReply, NativeTool
from tools.onec import OperationControls, OperationStatus


class _NoSearchTransport:
    async def list_tools(
        self,
        spec: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        del spec, controls
        raise AssertionError("indexed source search must not start the MCP transport")

    async def call(
        self,
        spec: McpServerSpec,
        tool: NativeTool,
        arguments: Mapping[str, object],
        controls: OperationControls,
    ) -> NativeReply:
        del spec, tool, arguments, controls
        raise AssertionError("indexed source search must not call files_search over MCP")

    async def close(self) -> None:
        return None


def _touch_changed(path: Path) -> None:
    info = path.stat()
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))


def test_persistent_source_index_reuses_and_incrementally_refreshes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    cache = tmp_path / "cache"
    source.mkdir()
    first = source / "CommonModules" / "Sales" / "Ext" / "Module.bsl"
    second = source / "Documents" / "Order.xml"
    first.parent.mkdir(parents=True)
    second.parent.mkdir(parents=True)
    first.write_text("Procedure CalculateNeedle()\nEndProcedure\n", encoding="utf-8")
    second.write_text("<Name>Order</Name>\n", encoding="utf-8")

    index = PersistentSourceSearchIndex(source, cache, "rev-1")
    cold = index.search("Needle", max_results=50, case_insensitive=True)
    assert [item.path.value for item in cold.matches] == ["CommonModules/Sales/Ext/Module.bsl"]
    assert cold.refresh.performed
    assert cold.refresh.added == 2
    assert cold.refresh.bytes_read == first.stat().st_size + second.stat().st_size

    warm = index.search("Needle", max_results=50, case_insensitive=True)
    assert not warm.refresh.performed
    assert warm.refresh.bytes_read == 0

    first.write_text("Procedure CalculateUpdatedNeedle()\nEndProcedure\n", encoding="utf-8")
    _touch_changed(first)
    stale = index.search("UpdatedNeedle", max_results=50, case_insensitive=True)
    assert stale.matches == ()
    assert not stale.refresh.performed

    index.invalidate()
    updated = index.search("UpdatedNeedle", max_results=50, case_insensitive=True)
    assert len(updated.matches) == 1
    assert updated.refresh.performed
    assert updated.refresh.changed == 1
    assert updated.refresh.bytes_read == first.stat().st_size

    reopened = PersistentSourceSearchIndex(source, cache, "rev-1")
    reopened_result = reopened.search("UpdatedNeedle", max_results=50, case_insensitive=True)
    assert reopened_result.refresh.performed
    assert reopened_result.refresh.unchanged == 2
    assert reopened_result.refresh.bytes_read == 0

    regex = reopened.search("Updated.*Needle", max_results=50, case_insensitive=True)
    assert len(regex.matches) == 1
    assert not regex.refresh.performed
    assert regex.used_trigram is False


def test_invalidated_index_detects_same_size_rewrite_with_restored_mtime(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    module = source / "Module.bsl"
    module.write_text("// OldNeedle\n", encoding="utf-8")
    index = PersistentSourceSearchIndex(source, tmp_path / "cache", "rev-generation")

    assert len(index.search("OldNeedle", max_results=50, case_insensitive=True).matches) == 1
    before = module.stat()
    time.sleep(0.02)
    module.write_text("// NewNeedle\n", encoding="utf-8")
    os.utime(module, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = module.stat()
    assert after.st_size == before.st_size
    assert after.st_mtime_ns == before.st_mtime_ns

    index.invalidate()
    updated = index.search("NewNeedle", max_results=50, case_insensitive=True)

    assert len(updated.matches) == 1
    assert updated.refresh.changed == 1
    assert updated.refresh.bytes_read == module.stat().st_size


def test_source_index_rejects_nested_repeat_regex_before_matching(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "Module.bsl").write_text("a" * 100_000 + "!\n", encoding="utf-8")
    index = PersistentSourceSearchIndex(source, tmp_path / "cache", "rev-regex")

    with pytest.raises(SourceSearchIndexError, match="unsafe") as raised:
        index.search("(a+)+$", max_results=50, case_insensitive=False)

    assert raised.value.invalid_pattern


def test_source_index_normalizes_cache_setup_oserror(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "Module.bsl").write_text("// Needle\n", encoding="utf-8")
    cache = tmp_path / "cache"
    cache.write_text("not a directory", encoding="utf-8")
    index = PersistentSourceSearchIndex(source, cache, "rev-cache-error")

    with pytest.raises(SourceSearchIndexError, match="cannot be opened"):
        index.search("Needle", max_results=50, case_insensitive=True)


def test_cancelled_search_does_not_wait_for_busy_generation_lock(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "Module.bsl").write_text("// Needle\n", encoding="utf-8")
    index = PersistentSourceSearchIndex(source, tmp_path / "cache", "rev-lock")
    search_lock = vars(index)["_search_lock"]
    cancelled = Event()
    search_lock.acquire()
    try:
        cancelled.set()
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                index.search,
                "Needle",
                max_results=50,
                case_insensitive=True,
                cancelled=cancelled.is_set,
            )
            with pytest.raises(SourceSearchIndexCancelled):
                future.result(timeout=0.5)
    finally:
        search_lock.release()


def test_content_revision_reuses_index_across_fresh_source_copy(tmp_path: Path) -> None:
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    cache = tmp_path / "cache"
    module = first_root / "CommonModules" / "Shared" / "Ext" / "Module.bsl"
    module.parent.mkdir(parents=True)
    module.write_text("Procedure CopyNeedle()\nEndProcedure\n", encoding="utf-8")
    shutil.copytree(first_root, second_root, copy_function=shutil.copy2)
    revision = "a" * 64

    first = PersistentSourceSearchIndex(first_root, cache, revision)
    assert first.search("CopyNeedle", max_results=50, case_insensitive=True).refresh.added == 1

    copied = PersistentSourceSearchIndex(second_root, cache, revision)
    warm = copied.search("CopyNeedle", max_results=50, case_insensitive=True)
    assert warm.refresh.unchanged == 1
    assert warm.refresh.bytes_read == 0


@pytest.mark.asyncio
async def test_default_product_transport_indexes_search_and_reuses_across_tasks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    module = source / "CommonModules" / "Pricing" / "Ext" / "Module.bsl"
    module.parent.mkdir(parents=True)
    module.write_text("Procedure ProductNeedle()\nEndProcedure\n", encoding="utf-8")

    monkeypatch.setattr(metadata_adapter_module, "SdkStdioTransport", _NoSearchTransport)
    monkeypatch.setattr(
        metadata_adapter_module,
        "_source_index_root",
        lambda: tmp_path / "index-temp",
    )
    # Exact pinned-runtime validation is covered independently. This integration
    # test replaces only the external MCP/SDK boundary so it can prove that normal
    # OneCMcpTools construction routes source search through the production index.
    monkeypatch.setattr(safe_adapter_module, "_runtime_materialization_reason", lambda _root: None)
    task_root = tmp_path / "tasks"
    evidence = task_root / "task-0001" / "evidence" / "mcp"
    evidence.mkdir(parents=True)
    revision = "b" * 64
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

    result = await tools.search_code("ProductNeedle")
    assert result.status is OperationStatus.SUCCEEDED
    assert result.value is not None
    assert [item.path.value for item in result.value] == ["CommonModules/Pricing/Ext/Module.bsl"]

    module.write_text("Procedure UpdatedProductNeedle()\nEndProcedure\n", encoding="utf-8")
    _touch_changed(module)
    stale = await tools.search_code("UpdatedProductNeedle")
    assert stale.status is OperationStatus.SUCCEEDED
    assert stale.value == ()

    tools.invalidate_source_search()
    updated = await tools.search_code("UpdatedProductNeedle")
    assert updated.status is OperationStatus.SUCCEEDED
    assert updated.value is not None
    assert [item.path.value for item in updated.value] == ["CommonModules/Pricing/Ext/Module.bsl"]
    await tools.close()

    second_evidence = task_root / "task-0002" / "evidence" / "mcp"
    second_evidence.mkdir(parents=True)
    second = OneCMcpTools(
        OneCMcpSettings(
            upstream_root=tmp_path / "mcp",
            python_executable=tmp_path / "python.exe",
            source_root=source,
            workspace_root=source,
            evidence_root=second_evidence,
        ),
        source_revision=revision,
    )
    vars(second)["_materialization_reason"] = None
    warm = await second.search_code("UpdatedProductNeedle")
    assert warm.status is OperationStatus.SUCCEEDED
    assert warm.value is not None
    assert len(warm.value) == 1
    await second.close()
