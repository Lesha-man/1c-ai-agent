from __future__ import annotations

import hashlib
import json
from typing import cast

import pytest

from agent._planner_types import PlannerBudget, PlanningDecision
from agent.planner import Planner
from integrations.llm import ScriptedModel, ScriptedStep
from tests.test_planner import FakeTools, NOW, _bundle, _plan, _response, _state
from tools.onec import (
    CapabilityName,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    SourcePath,
    TextSnapshot,
)

_PREFETCH_ID = "followup-prefetch-source-1"


class _LargeSourceTools(FakeTools):
    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls,
    ) -> OperationResult[TextSnapshot]:
        del controls
        content = "X" * 20_000
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=TextSnapshot(
                path,
                content,
                hashlib.sha256(content.encode()).hexdigest(),
            ),
        )


@pytest.mark.asyncio
async def test_truncated_prefetch_cannot_authorize_mutating_resource() -> None:
    state = _state()
    tools = cast(OneCTools, _LargeSourceTools())
    model = ScriptedModel(
        (ScriptedStep(response=_response(_plan(state, evidence=_PREFETCH_ID))),)
    )

    result = await Planner(
        model,
        tools,
        budget=PlannerBudget(max_follow_up_evidence_chars=512),
    ).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.BLOCKED
    assert result.model_turns == 1
    assert result.follow_up_calls == 1
    assert "not linked" in result.reason
    assert len(model.received_requests) == 1
    prefetch = next(
        item
        for item in model.received_requests[0].segments
        if item.segment_id == _PREFETCH_ID
    )
    bounded = json.loads(prefetch.content)
    assert bounded["context_truncated"] is True
    assert bounded["full_payload_sha256"]
