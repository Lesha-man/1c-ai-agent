from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

import pytest

from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools
from integrations.onec_mcp.source_search_index import PersistentSourceSearchIndex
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
    assert [item.path.value for item in cold.matches] == [
        "CommonModules/Sales/Ext/Module.bsl"
    ]
    assert cold.refresh.added == 2
    assert cold.refresh.bytes_read == first.stat().st_size + second.stat().st_size

    warm = index.search("Needle", max_results=50, case_insensitive=True)
    assert warm.refresh.unchanged == 2
    assert warm.refresh.bytes_read == 0

    first.write_text("Procedure CalculateUpdatedNeedle()\nEndProcedure\n", encoding="utf-8")
    _touch_changed(first)
    updated = index.search("UpdatedNeedle", max_results=50, case_insensitive=True)
    assert len(updated.matches) == 1
    assert updated.refresh.changed == 1
    assert updated.refresh.bytes_read == first.stat().st_size

    reopened = PersistentSourceSearchIndex(source, cache, "rev-1")
    reopened_result = reopened.search("UpdatedNeedle", max_results=50, case_insensitive=True)
    assert reopened_result.refresh.unchanged == 2
    assert reopened_result.refresh.bytes_read == 0

    regex = reopened.search("Updated.Needle", max_results=50, case_insensitive=True)
    assert len(regex.matches) == 1
    assert regex.used_trigram is False


@pytest.mark.asyncio
async def test_product_onec_search_uses_persistent_index_not_files_search_transport(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    module = source / "CommonModules" / "Pricing" / "Ext" / "Module.bsl"
    module.parent.mkdir(parents=True)
    module.write_text("Procedure ProductNeedle()\nEndProcedure\n", encoding="utf-8")

    task_root = tmp_path / "tasks"
    evidence = task_root / "task-0001" / "evidence" / "mcp"
    evidence.mkdir(parents=True)
    settings = OneCMcpSettings(
        upstream_root=tmp_path / "mcp",
        python_executable=tmp_path / "python.exe",
        source_root=source,
        workspace_root=source,
        evidence_root=evidence,
    )
    tools = OneCMcpTools(
        settings,
        transport=_NoSearchTransport(),
        source_revision="rev-product",
    )
    vars(tools)["_materialization_reason"] = None

    result = await tools.search_code("ProductNeedle")

    assert result.status is OperationStatus.SUCCEEDED
    assert result.value is not None
    assert [item.path.value for item in result.value] == [
        "CommonModules/Pricing/Ext/Module.bsl"
    ]
    assert any(item.code == "source_index.refresh" for item in result.diagnostics)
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
        transport=_NoSearchTransport(),
        source_revision="rev-product",
    )
    vars(second)["_materialization_reason"] = None
    warm = await second.search_code("ProductNeedle")
    assert warm.status is OperationStatus.SUCCEEDED
    diagnostic = next(item for item in warm.diagnostics if item.code == "source_index.refresh")
    assert "reread_bytes=0" in diagnostic.message
    await second.close()
