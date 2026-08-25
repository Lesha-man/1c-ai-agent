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
from tools.workspace import Workspace, WorkspacePath

_LOGICAL_BASE = b"Procedure Calculation()\n    Result = 0;\nEndProcedure\n"


class _LogicalContextWorkspace(FakeWorkspace):
    def read_logical_bytes(self, path: WorkspacePath) -> bytes | None:
        assert path == WorkspacePath(PATH.value)
        return _LOGICAL_BASE


def _response(
    *,
    path: str = PATH.value,
    sha256: str | None = None,
    content: str = UPDATED,
) -> RawModelResponse:
    digest = hashlib.sha256(ORIGINAL).hexdigest() if sha256 is None else sha256
    return RawModelResponse(
        ModelFinishReason.STOP,
        structured_output_json=json.dumps(
            {"edits": [{"path": path, "expected_sha256": digest, "content": content}]}
        ),
    )


@pytest.mark.asyncio
async def test_initial_authoring_returns_hash_bound_authorized_edit() -> None:
    state, plan = _state_and_plan()
    workspace = FakeWorkspace()
    model = ScriptedModel((ScriptedStep(response=_response()),))

    result = await InitialEditAuthor(model, cast(Workspace, workspace)).author(state, plan)

    assert result.decision is InitialAuthoringDecision.SUCCEEDED
    assert result.edits[0].path == PATH
    assert result.edits[0].expected_sha256 == hashlib.sha256(ORIGINAL).hexdigest()
    assert result.edits[0].content == UPDATED
    request = model.received_requests[0]
    state_segment = next(
        item for item in request.segments if item.segment_id == "initial-edit-state"
    )
    payload = json.loads(state_segment.content)
    assert payload["authorized_sources"] == [
        {
            "path": PATH.value,
            "sha256": hashlib.sha256(ORIGINAL).hexdigest(),
            "content": ORIGINAL.decode("utf-8"),
        }
    ]
    assert OTHER.value not in state_segment.content


@pytest.mark.asyncio
async def test_initial_authoring_includes_distinct_logical_base_as_read_only_context() -> None:
    state, plan = _state_and_plan()
    workspace = _LogicalContextWorkspace()
    model = ScriptedModel((ScriptedStep(response=_response()),))

    result = await InitialEditAuthor(model, cast(Workspace, workspace)).author(state, plan)

    assert result.decision is InitialAuthoringDecision.SUCCEEDED
    request = model.received_requests[0]
    policy_segment = next(
        item for item in request.segments if item.segment_id == "initial-edit-policy"
    )
    state_segment = next(
        item for item in request.segments if item.segment_id == "initial-edit-state"
    )
    source = json.loads(state_segment.content)["authorized_sources"][0]
    assert source == {
        "path": PATH.value,
        "sha256": hashlib.sha256(ORIGINAL).hexdigest(),
        "content": ORIGINAL.decode("utf-8"),
        "logical_base_sha256": hashlib.sha256(_LOGICAL_BASE).hexdigest(),
        "logical_base_content": _LOGICAL_BASE.decode("utf-8"),
    }
    assert "read-only context only" in policy_segment.content
    assert "never use logical_base_sha256 as writable authorization" in policy_segment.content


@pytest.mark.asyncio
async def test_logical_base_hash_cannot_authorize_writable_extension_edit() -> None:
    state, plan = _state_and_plan()
    model = ScriptedModel(
        (
            ScriptedStep(
                response=_response(sha256=hashlib.sha256(_LOGICAL_BASE).hexdigest())
            ),
        )
    )

    result = await InitialEditAuthor(
        model,
        cast(Workspace, _LogicalContextWorkspace()),
    ).author(state, plan)

    assert result.decision is InitialAuthoringDecision.BLOCKED
    assert "stale or fabricated" in result.reason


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
async def test_initial_authoring_rejects_stale_or_fabricated_hash() -> None:
    state, plan = _state_and_plan()
    model = ScriptedModel((ScriptedStep(response=_response(sha256="0" * 64)),))

    result = await InitialEditAuthor(model, cast(Workspace, FakeWorkspace())).author(state, plan)

    assert result.decision is InitialAuthoringDecision.BLOCKED
    assert "stale or fabricated" in result.reason


@pytest.mark.asyncio
async def test_initial_authoring_rejects_edit_outside_plan_authorized_paths() -> None:
    state, plan = _state_and_plan()
    model = ScriptedModel((ScriptedStep(response=_response(path=OTHER.value)),))

    result = await InitialEditAuthor(model, cast(Workspace, FakeWorkspace())).author(state, plan)

    assert result.decision is InitialAuthoringDecision.BLOCKED
    assert "outside plan-authorized" in result.reason


@pytest.mark.asyncio
async def test_initial_authoring_rejects_noop_edit() -> None:
    state, plan = _state_and_plan()
    model = ScriptedModel((ScriptedStep(response=_response(content=ORIGINAL.decode("utf-8"))),))

    result = await InitialEditAuthor(model, cast(Workspace, FakeWorkspace())).author(state, plan)

    assert result.decision is InitialAuthoringDecision.BLOCKED
    assert "no-op" in result.reason


@pytest.mark.asyncio
async def test_initial_authoring_rejects_empty_edit_set_even_if_schema_accepts_array() -> None:
    state, plan = _state_and_plan()
    model = ScriptedModel(
        (
            ScriptedStep(
                response=RawModelResponse(
                    ModelFinishReason.STOP,
                    structured_output_json=json.dumps({"edits": []}),
                )
            ),
        )
    )

    result = await InitialEditAuthor(model, cast(Workspace, FakeWorkspace())).author(state, plan)

    assert result.decision is InitialAuthoringDecision.BLOCKED
    assert "at least one edit" in result.reason
