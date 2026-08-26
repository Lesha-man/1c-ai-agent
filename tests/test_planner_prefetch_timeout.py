from __future__ import annotations

import json
from typing import cast

import pytest

from agent._planner_types import PlanningDecision
from agent.planner import Planner
from integrations.llm import ScriptedModel, ScriptedStep
from tests.test_planner import FakeTools, NOW, _bundle, _state
from tools.model import ModelFinishReason, RawModelResponse
from tools.onec import (
    CapabilityName,
    FailureKind,
    MutationState,
    OneCTools,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    Retryability,
    SourcePath,
    TextSnapshot,
)

_PREFETCH_ID = "followup-prefetch-source-1"


class _TimeoutSourceTools(FakeTools):
    def __init__(self) -> None:
        super().__init__()
        self.read_controls: list[OperationControls] = []

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls,
    ) -> OperationResult[TextSnapshot]:
        del path
        self.read_controls.append(controls)
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.FAILED,
            17.0,
            OperationScope.full(),
            failure=OperationFailure(
                FailureKind.TIMEOUT,
                "bounded timeout",
                Retryability.SAFE,
                MutationState.NOT_MUTATED,
            ),
        )


@pytest.mark.asyncio
async def test_prefetch_preserves_timeout_controls_and_failure_evidence() -> None:
    state = _state()
    raw_tools = _TimeoutSourceTools()
    tools = cast(OneCTools, raw_tools)
    controls = OperationControls(timeout_seconds=17.0)
    model = ScriptedModel(
        (
            ScriptedStep(
                response=RawModelResponse(
                    ModelFinishReason.STOP,
                    structured_output_json=json.dumps(
                        {
                            "decision": "needs-human",
                            "reason": "The bounded source read timed out.",
                        }
                    ),
                )
            ),
        )
    )

    result = await Planner(model, tools).plan(
        state,
        _bundle(state),
        now=NOW,
        operation_controls=controls,
    )

    assert result.decision is PlanningDecision.NEEDS_HUMAN
    assert result.model_turns == 1
    assert result.follow_up_calls == 1
    assert raw_tools.read_controls == [controls]
    assert raw_tools.mutations == []
    assert len(model.received_requests) == 1
    prefetch = next(
        item
        for item in model.received_requests[0].segments
        if item.segment_id == _PREFETCH_ID
    )
    payload = json.loads(prefetch.content)
    assert payload["status"] == "failed"
    assert payload["failure"]["kind"] == "timeout"
    assert payload["failure"]["retryability"] == "safe"
