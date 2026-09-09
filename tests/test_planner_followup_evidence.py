from __future__ import annotations

import json
from typing import cast

import pytest

from agent._planner_tools import _bounded_payload, execute_follow_up
from tools.model import ToolCallIntent
from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityName,
    OneCTools,
    OperationResult,
    OperationScope,
    OperationStatus,
    SearchMatch,
    SourcePath,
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
