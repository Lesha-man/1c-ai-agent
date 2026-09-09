from __future__ import annotations

from dataclasses import replace

import integrations.llm.openai.adapter as adapter_module
from agent._planner_context import build_planner_request
from agent._planner_types import PlannerBudget
from integrations.llm.openai import OpenAIResponsesSettings
from tests.test_planner import _bundle, _state, _tools
from tools.model import ContextSegmentKind, ModelRequest


def _planner_request(skill_id: str) -> ModelRequest:
    state = _state()
    discovery = replace(_bundle(state), selected_skill_ids=(skill_id,))
    tools, _ = _tools()
    return build_planner_request(
        state=state,
        discovery=discovery,
        tools=tools,
        follow_up=(),
        turn=1,
        budget=PlannerBudget(),
    )


def _cache_key(request: ModelRequest) -> str:
    payload = adapter_module._build_request_payload(
        request,
        OpenAIResponsesSettings(
            "gpt-5.6-terra",
            reasoning_effort="high",
            max_transport_retries=0,
        ),
    )
    value = payload["prompt_cache_key"]
    assert isinstance(value, str)
    return value


def test_planner_selected_skill_is_part_of_stable_cache_prefix() -> None:
    first = _planner_request("skill-one")
    second = _planner_request("skill-two")

    assert [segment.kind for segment in first.segments[:5]] == [
        ContextSegmentKind.SYSTEM_POLICY,
        ContextSegmentKind.TOOL_EVIDENCE,
        ContextSegmentKind.SELECTED_SKILL,
        ContextSegmentKind.TASK_STATE,
        ContextSegmentKind.USER_GOAL,
    ]
    assert first.segments[1].segment_id == "planner-capability-contract"
    assert first.segments[1].cache_stable is True
    assert first.segments[3].cache_stable is False
    assert _cache_key(first) != _cache_key(second)
