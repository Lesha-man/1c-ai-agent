from __future__ import annotations

import hashlib
import json
from typing import cast

import pytest

from agent._planner_tools import _bounded_payload, execute_follow_up
from tools.backends import BackendTrust, ToolBackendIdentity
from tools.model import ToolCallIntent
from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityManifest,
    CapabilityName,
    OneCTools,
    OperationResult,
    OperationScope,
    OperationStatus,
    SearchMatch,
    SourcePath,
)
from tools.runtime_diagnostics import (
    EventLogRequest,
    EventLogResult,
    QueryCell,
    QueryColumn,
    QueryRow,
    QueryValueKind,
    ReadOnlyQueryRequest,
    ReadOnlyQueryResult,
    runtime_diagnostic_capabilities,
)


class SearchTools:
    async def search_code(
        self,
        query: str,
        controls: object,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del controls
        assert query == "Resolved"
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=(
                SearchMatch(
                    SourcePath("CommonModules/Resolved/Ext/Module.bsl"),
                    "Resolved",
                    1,
                ),
            ),
        )


@pytest.mark.asyncio
async def test_follow_up_evidence_surfaces_validator_id() -> None:
    call = ToolCallIntent._validated(
        call_id="call-1",
        name=CapabilityName.SEARCH_CODE,
        arguments_json='{"query":"Resolved"}',
    )

    result = await execute_follow_up(
        cast(OneCTools, SearchTools()),
        call,
        DEFAULT_CONTROLS,
        max_chars=4096,
    )

    payload = json.loads(result.evidence.content)
    assert result.evidence.segment_id == "followup-call-1"
    assert payload["evidence_id"] == result.evidence.segment_id
    assert "CommonModules/Resolved/Ext/Module.bsl" in result.evidence.resource_refs


class RuntimeDiagnosticTools:
    def __init__(self) -> None:
        self.identity = ToolBackendIdentity(
            "diagnostics-test",
            "test",
            "8.3.27.1644",
            "tests.RuntimeDiagnosticTools",
            BackendTrust.REPOSITORY,
        )

    def capabilities(self) -> CapabilityManifest:
        return runtime_diagnostic_capabilities()

    async def read_only_query(
        self,
        request: ReadOnlyQueryRequest,
        controls: object,
    ) -> OperationResult[ReadOnlyQueryResult]:
        del controls
        assert request.text == "SELECT 1 AS Probe"
        return OperationResult(
            CapabilityName.READ_ONLY_QUERY,
            OperationStatus.SUCCEEDED,
            0.01,
            OperationScope.full(),
            value=ReadOnlyQueryResult(
                self.identity,
                (QueryColumn("Probe"),),
                (QueryRow((QueryCell(QueryValueKind.INTEGER, "1"),)),),
            ),
        )

    async def read_event_log(
        self,
        request: EventLogRequest,
        controls: object,
    ) -> OperationResult[EventLogResult]:
        del request, controls
        raise AssertionError("event log is not expected in this test")


@pytest.mark.asyncio
async def test_runtime_diagnostic_follow_up_preserves_semantic_request_provenance() -> None:
    arguments_json = '{"text":"SELECT 1 AS Probe"}'
    call = ToolCallIntent._validated(
        call_id="query-1",
        name=CapabilityName.READ_ONLY_QUERY,
        arguments_json=arguments_json,
    )

    result = await execute_follow_up(
        cast(OneCTools, RuntimeDiagnosticTools()),
        call,
        DEFAULT_CONTROLS,
        max_chars=4096,
    )

    payload = json.loads(result.evidence.content)
    canonical = json.dumps(
        {"text": "SELECT 1 AS Probe"},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    expected_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert payload["semantic_request"] == {"text": "SELECT 1 AS Probe"}
    assert f"request-sha256={expected_sha256}" in result.evidence.provenance
    assert result.evidence.provenance.endswith(":diagnostics-test:8.3.27.1644")


def test_bounded_follow_up_preserves_evidence_id_when_truncated() -> None:
    bounded = _bounded_payload(
        {
            "evidence_id": "followup-call-1",
            "payload": "x" * 1000,
        },
        max_chars=220,
    )

    payload = json.loads(bounded)
    assert len(bounded) <= 220
    assert payload["context_truncated"] is True
    assert payload["evidence_id"] == "followup-call-1"
