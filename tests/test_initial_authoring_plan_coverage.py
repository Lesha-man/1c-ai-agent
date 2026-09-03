from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import cast

import pytest

from agent._planner_types import Plan, PlannedResource, PlannedResourceKind
from agent.authoring import InitialAuthoringDecision, InitialEditAuthor
from agent.state import TaskState
from integrations.llm.scripted import ScriptedModel, ScriptedStep
from tests.executor_test_support import ORIGINAL, OTHER, PATH, FakeWorkspace, _state_and_plan
from tools.model import ModelFinishReason, RawModelResponse
from tools.onec import SourcePath
from tools.workspace import Workspace

_OTHER_SOURCE = SourcePath(OTHER.value)
_OTHER_ORIGINAL = b"Procedure Other()\nEndProcedure\n"


def _response(*, include_other: bool) -> RawModelResponse:
    patches: list[dict[str, object]] = [
        {
            "path": PATH.value,
            "expected_sha256": hashlib.sha256(ORIGINAL).hexdigest(),
            "operations": [
                {
                    "old_fragment": "    Result = 1;",
                    "replacement": "    Result = 2;",
                }
            ],
        }
    ]
    if include_other:
        patches.append(
            {
                "path": _OTHER_SOURCE.value,
                "expected_sha256": hashlib.sha256(_OTHER_ORIGINAL).hexdigest(),
                "operations": [
                    {
                        "old_fragment": "Procedure Other()",
                        "replacement": "Procedure OtherAdjusted()",
                    }
                ],
            }
        )
    return RawModelResponse(
        ModelFinishReason.STOP,
        structured_output_json=json.dumps({"patches": patches}),
    )


def _multi_source_state_and_plan() -> tuple[TaskState, Plan]:
    state, plan = _state_and_plan()
    resource = PlannedResource(
        "source-other",
        PlannedResourceKind.SOURCE_PATH,
        _OTHER_SOURCE.value,
        True,
        "Second plan-authorized source used to exercise exact first-attempt coverage.",
        ("discovery-1",),
    )
    implementation_steps = tuple(
        replace(step, resource_ids=("source", "source-other"))
        if step.step_id in {"write", "load"}
        else step
        for step in plan.implementation_steps
    )
    verification_steps = tuple(
        replace(step, resource_ids=("source", "source-other"))
        for step in plan.verification_steps
    )
    return state, replace(
        plan,
        resources=(*plan.resources, resource),
        implementation_steps=implementation_steps,
        verification_steps=verification_steps,
    )


@pytest.mark.asyncio
async def test_initial_authoring_corrects_subset_of_plan_mutating_sources_once() -> None:
    state, plan = _multi_source_state_and_plan()
    model = ScriptedModel(
        (
            ScriptedStep(response=_response(include_other=False)),
            ScriptedStep(response=_response(include_other=True)),
        )
    )

    result = await InitialEditAuthor(model, cast(Workspace, FakeWorkspace())).author(state, plan)

    assert result.decision is InitialAuthoringDecision.SUCCEEDED
    assert {item.path for item in result.edits} == {PATH, _OTHER_SOURCE}
    assert len(model.received_requests) == 2
    correction = next(
        item
        for item in model.received_requests[1].segments
        if item.segment_id == "initial-edit-policy"
    )
    assert "patch every plan-authorized mutating source exactly once" in correction.content
    assert "validator_feedback=" in correction.content
