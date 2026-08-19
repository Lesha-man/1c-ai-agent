from __future__ import annotations

import json
import sys
import time
from collections.abc import Mapping
from pathlib import Path

import pytest

from agent._planner_tools import execute_follow_up
from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools, metadata_adapter
from integrations.onec_mcp.adapter import UPSTREAM_REVISION
from integrations.onec_mcp.transport import McpServerSpec, NativeReply, NativeTool
from tools._model_semantic_tools import semantic_tool_schemas
from tools.metadata_inspection import MetadataInspectionRequest, MetadataOwnership
from tools.model import ToolCallIntent
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    MutationEffect,
    MutationState,
    OperationControls,
    OperationStatus,
)


class NoCallTransport:
    def __init__(self) -> None:
        self.calls = 0

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        del server, controls
        self.calls += 1
        return frozenset()

    async def call(
        self,
        server: McpServerSpec,
        tool: NativeTool,
        arguments: Mapping[str, object],
        controls: OperationControls,
    ) -> NativeReply:
        del server, tool, arguments, controls
        self.calls += 1
        raise AssertionError("metadata inspection must not invoke MCP transport")

    async def close(self) -> None:
        return None


class CancelledToken:
    @property
    def is_cancelled(self) -> bool:
        return True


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
    (upstream / ".onec-mcp-revision").write_text(f"{UPSTREAM_REVISION}\n", encoding="utf-8")
    source = tmp_path / "source"
    source.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return OneCMcpSettings(
        upstream_root=upstream,
        python_executable=Path(sys.executable).resolve(),
        source_root=source,
        workspace_root=workspace,
        evidence_root=tmp_path / "evidence",
    )


def _catalog(settings: OneCMcpSettings, *, attribute_count: int = 1) -> None:
    path = settings.source_root / "Catalogs" / "Items.xml"
    path.parent.mkdir(parents=True)
    attributes = "".join(
        f"<Attribute><Properties><Name>Code{index}</Name></Properties></Attribute>"
        for index in range(attribute_count)
    )
    path.write_text(
        "<MetaDataObject><Catalog><Properties><Name>Items</Name></Properties>"
        f"<ChildObjects>{attributes}</ChildObjects></Catalog></MetaDataObject>",
        encoding="utf-8",
    )


def _request(ownership: MetadataOwnership | None = None) -> MetadataInspectionRequest:
    return MetadataInspectionRequest(ConfigurationTarget("Catalog", "Items"), ownership)


def test_manifest_declares_metadata_inspection_as_intrinsically_read_only(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    adapter = OneCMcpTools(settings, transport=NoCallTransport(), source_revision="rev-1")

    capability = adapter.capabilities().require(CapabilityName.INSPECT_METADATA)

    assert capability.mutation_effect is MutationEffect.READ_ONLY
    assert capability.supports_partial
    assert not capability.requires_baseline
    assert capability.supports_cancellation


def test_model_schema_exposes_normalized_metadata_inspection_not_raw_xml(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    adapter = OneCMcpTools(settings, transport=NoCallTransport())

    schemas = semantic_tool_schemas(adapter.capabilities())
    schema = next(item for item in schemas if item.name is CapabilityName.INSPECT_METADATA)
    payload = schema.to_dict()

    assert schema.mutation_effect is MutationEffect.READ_ONLY
    assert "raw XML" in schema.description
    assert payload["arguments"] == {
        "type": "object",
        "properties": {
            "target": {
                "type": "object",
                "properties": {
                    "object_type": {"type": "string", "maxLength": 128},
                    "name": {"type": "string", "maxLength": 128},
                    "ownership": {
                        "type": "string",
                        "enum": ["base", "extension"],
                        "maxLength": 16,
                    },
                },
                "required": ["object_type", "name"],
                "additionalProperties": False,
                "maxProperties": 3,
            }
        },
        "required": ["target"],
        "additionalProperties": False,
        "maxProperties": 1,
    }


@pytest.mark.asyncio
async def test_metadata_inspection_returns_normalized_revisioned_evidence_without_transport(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    _catalog(settings)
    transport = NoCallTransport()
    adapter = OneCMcpTools(settings, transport=transport, source_revision="source-revision-42")

    result = await adapter.inspect_metadata(_request())

    assert result.status is OperationStatus.SUCCEEDED
    assert result.value is not None
    assert result.value.ownership is MetadataOwnership.BASE
    assert result.value.provenance.source_revision == "source-revision-42"
    assert result.value.provenance.source_path.value == "Catalogs/Items.xml"
    assert [item.name for item in result.value.attributes] == ["Code0"]
    assert transport.calls == 0


@pytest.mark.asyncio
async def test_base_adapter_does_not_mislabel_explicit_extension_request(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _catalog(settings)
    adapter = OneCMcpTools(settings, transport=NoCallTransport(), source_revision="base-rev")

    result = await adapter.inspect_metadata(_request(MetadataOwnership.EXTENSION))

    assert result.status is OperationStatus.FAILED
    assert result.value is None
    assert [item.code for item in result.diagnostics] == ["metadata.not_found"]


@pytest.mark.asyncio
async def test_planner_follow_up_receives_bounded_normalized_metadata_with_provenance(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    _catalog(settings)
    adapter = OneCMcpTools(settings, transport=NoCallTransport(), source_revision="rev-plan")
    call = ToolCallIntent._validated(
        call_id="inspect-items",
        name=CapabilityName.INSPECT_METADATA,
        arguments_json='{"target":{"name":"Items","object_type":"Catalog","ownership":"base"}}',
    )

    result = await execute_follow_up(
        adapter,
        call,
        OperationControls(timeout_seconds=1.0),
        max_chars=4096,
    )

    payload = json.loads(result.evidence.content)
    inspection = payload["inspection"]
    assert inspection["target"] == "Catalog.Items"
    assert inspection["ownership"] == "base"
    assert inspection["attributes"] == [{"kind": "attribute", "name": "Code0", "type": None}]
    assert inspection["provenance"]["revision"] == "rev-plan"
    assert len(inspection["provenance"]["sha256"]) == 64
    assert "<MetaDataObject" not in result.evidence.content
    assert result.chars <= 4096
    assert result.evidence.provenance.startswith(
        "inspect_metadata:Catalog.Items:base:base:rev-plan:"
    )


@pytest.mark.asyncio
async def test_planner_follow_up_context_bound_remains_valid_json_and_explicitly_truncated(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    _catalog(settings, attribute_count=40)
    adapter = OneCMcpTools(settings, transport=NoCallTransport(), source_revision="rev-bounded")
    call = ToolCallIntent._validated(
        call_id="inspect-bounded",
        name=CapabilityName.INSPECT_METADATA,
        arguments_json='{"target":{"name":"Items","object_type":"Catalog"}}',
    )

    result = await execute_follow_up(
        adapter,
        call,
        OperationControls(timeout_seconds=1.0),
        max_chars=300,
    )

    payload = json.loads(result.evidence.content)
    assert payload["context_truncated"] is True
    assert len(payload["full_payload_sha256"]) == 64
    assert isinstance(payload["payload_prefix"], str)
    assert result.chars <= 300


@pytest.mark.asyncio
async def test_metadata_not_found_preserves_specific_bounded_diagnostic(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    adapter = OneCMcpTools(settings, transport=NoCallTransport())

    result = await adapter.inspect_metadata(_request())

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.SOURCE_VALIDATION
    assert [item.code for item in result.diagnostics] == ["metadata.not_found"]


@pytest.mark.asyncio
async def test_metadata_inspection_cancellation_is_non_mutating_and_skips_source_read(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    transport = NoCallTransport()
    adapter = OneCMcpTools(settings, transport=transport)

    result = await adapter.inspect_metadata(
        _request(),
        OperationControls(timeout_seconds=1.0, cancellation=CancelledToken()),
    )

    assert result.status is OperationStatus.CANCELLED
    assert result.failure is not None
    assert result.failure.mutation_state is MutationState.NOT_MUTATED
    assert transport.calls == 0


@pytest.mark.asyncio
async def test_metadata_inspection_timeout_is_safe_and_non_mutating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(tmp_path)
    adapter = OneCMcpTools(settings, transport=NoCallTransport())

    def slow_inspection(*args: object, **kwargs: object) -> None:
        del args, kwargs
        time.sleep(0.05)

    monkeypatch.setattr(metadata_adapter, "inspect_metadata_source", slow_inspection)
    result = await adapter.inspect_metadata(
        _request(),
        OperationControls(timeout_seconds=0.001),
    )

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.mutation_state is MutationState.NOT_MUTATED
    assert result.failure.kind is FailureKind.TIMEOUT
