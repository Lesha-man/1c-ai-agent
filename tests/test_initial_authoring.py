from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import cast

import pytest

from agent._planner_types import PlanChangeClass
from agent.authoring import InitialAuthoringDecision, InitialEditAuthor
from integrations.llm.scripted import ScriptedModel, ScriptedStep
from tests.executor_test_support import (
    ORIGINAL,
    OTHER,
    PATH,
    UPDATED,
    FakeWorkspace,
    _state_and_plan,
)
from tools.model import ModelFinishReason, RawModelResponse
from tools.workspace import Workspace

_OLD_LINE = "    Result = 1;"
_UPDATED_LINE = "    Result = 2;"


def _response(
    *,
    path: str = PATH.value,
    sha256: str | None = None,
    old_fragment: str = _OLD_LINE,
    replacement: str = _UPDATED_LINE,
) -> RawModelResponse:
    digest = hashlib.sha256(ORIGINAL).hexdigest() if sha256 is None else sha256
    return RawModelResponse(
        ModelFinishReason.STOP,
        structured_output_json=json.dumps(
            {
                "patches": [
                    {
                        "path": path,
                        "expected_sha256": digest,
                        "operations": [
                            {
                                "old_fragment": old_fragment,
                                "replacement": replacement,
                            }
                        ],
                    }
                ]
            }
        ),
    )


def _empty_response() -> RawModelResponse:
    return RawModelResponse(
        ModelFinishReason.STOP,
        structured_output_json=json.dumps({"patches": []}),
    )


@pytest.mark.asyncio
async def test_initial_authoring_returns_hash_bound_authorized_edit_from_compact_patch() -> None:
    state, plan = _state_and_plan()
    workspace = FakeWorkspace()
    model = ScriptedModel((ScriptedStep(response=_response()),))

    result = await InitialEditAuthor(model, cast(Workspace, workspace)).author(state, plan)

    assert result.decision is InitialAuthoringDecision.SUCCEEDED
    assert result.edits[0].path == PATH
    expected_sha256 = hashlib.sha256(ORIGINAL).hexdigest()
    assert result.edits[0].expected_sha256 == expected_sha256
    assert result.edits[0].content == UPDATED
    request = model.received_requests[0]
    state_segment = next(
        item for item in request.segments if item.segment_id == "initial-edit-state"
    )
    payload = json.loads(state_segment.content)
    assert payload["authorized_sources"] == [
        {
            "path": PATH.value,
            "sha256": expected_sha256,
            "content": ORIGINAL.decode("utf-8"),
        }
    ]
    assert OTHER.value not in state_segment.content
    assert request.output_schema is not None
    schema = request.output_schema.to_json_schema()
    properties = cast(dict[str, object], schema["properties"])
    patches = cast(dict[str, object], properties["patches"])
    patch_item = cast(dict[str, object], patches["items"])
    patch_properties = cast(dict[str, object], patch_item["properties"])
    assert "content" not in patch_properties
    path_schema = cast(dict[str, object], patch_properties["path"])
    sha_schema = cast(dict[str, object], patch_properties["expected_sha256"])
    assert path_schema["enum"] == [PATH.value]
    assert sha_schema["enum"] == [expected_sha256]
    assert sha_schema["minLength"] == 64
    assert sha_schema["maxLength"] == 64
    operations = cast(dict[str, object], patch_properties["operations"])
    assert operations["maxItems"] == 12
    assert patches["maxItems"] == 1
    assert request.budget.max_structured_output_chars == 65_536


@pytest.mark.asyncio
async def test_initial_authoring_routes_form_plan_without_model_authored_source_edits() -> None:
    state, plan = _state_and_plan()
    form_plan = replace(plan, change_class=PlanChangeClass.FORM)
    model = ScriptedModel(())

    result = await InitialEditAuthor(model, cast(Workspace, FakeWorkspace())).author(
        state,
        form_plan,
    )

    assert result.decision is InitialAuthoringDecision.SUCCEEDED
    assert result.edits == ()
    assert "FormTools" in result.reason
    assert model.received_requests == ()


@pytest.mark.asyncio
async def test_initial_authoring_rejects_stale_or_fabricated_hash_at_schema_boundary() -> None:
    state, plan = _state_and_plan()
    model = ScriptedModel((ScriptedStep(response=_response(sha256="0" * 64)),))

    result = await InitialEditAuthor(model, cast(Workspace, FakeWorkspace())).author(state, plan)

    assert result.decision is InitialAuthoringDecision.BLOCKED
    assert "stale or fabricated" in result.reason
    assert len(model.received_requests) == 1


@pytest.mark.asyncio
async def test_initial_authoring_rejects_patch_outside_plan_authorized_paths() -> None:
    state, plan = _state_and_plan()
    model = ScriptedModel((ScriptedStep(response=_response(path=OTHER.value)),))

    result = await InitialEditAuthor(model, cast(Workspace, FakeWorkspace())).author(state, plan)

    assert result.decision is InitialAuthoringDecision.BLOCKED
    assert "outside plan-authorized" in result.reason
    assert len(model.received_requests) == 1


@pytest.mark.asyncio
async def test_initial_authoring_rejects_noop_patch_after_one_correction() -> None:
    state, plan = _state_and_plan()
    invalid = _response(replacement=_OLD_LINE)
    model = ScriptedModel(
        (
            ScriptedStep(response=invalid),
            ScriptedStep(response=invalid),
        )
    )

    result = await InitialEditAuthor(model, cast(Workspace, FakeWorkspace())).author(state, plan)

    assert result.decision is InitialAuthoringDecision.BLOCKED
    assert "no-op" in result.reason
    assert len(model.received_requests) == 2


@pytest.mark.asyncio
async def test_initial_authoring_rejects_empty_patch_set_after_one_correction() -> None:
    state, plan = _state_and_plan()
    invalid = _empty_response()
    model = ScriptedModel(
        (
            ScriptedStep(response=invalid),
            ScriptedStep(response=invalid),
        )
    )

    result = await InitialEditAuthor(model, cast(Workspace, FakeWorkspace())).author(state, plan)

    assert result.decision is InitialAuthoringDecision.BLOCKED
    assert "at least one patch" in result.reason
    assert len(model.received_requests) == 2
