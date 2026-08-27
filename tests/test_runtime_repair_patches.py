from __future__ import annotations

import hashlib
import json
from typing import cast

import pytest

from agent.orchestrator import OrchestrationDecision, RepairOrchestrator
from agent.retry import RetryController, _corrective_schema
from integrations.llm import ScriptedModel, ScriptedStep
from integrations.runtime_repair_patches import RepairPatchModelGateway
from tests.executor_test_support import (
    NOW,
    PATH,
    UPDATED,
    FakeWorkspace,
    _edit,
    _state_and_plan,
    _success_check,
)
from tests.test_acceptance_retry import REPAIRED, SequencedCheckTools, _failed_check
from tools.model import (
    ContextBudget,
    ContextSegment,
    ContextSegmentKind,
    ModelFailureKind,
    ModelFinishReason,
    ModelRequest,
    ModelUsage,
    RawModelResponse,
)
from tools.onec import OneCTools
from tools.workspace import Workspace, WorkspacePath


def _patch_payload(*, digest: str, replacement: str = "    Result = 3;") -> dict[str, object]:
    return {
        "decision": "retry",
        "diagnosis": "Designer evidence identifies the localized defect.",
        "justification": "Patch only the current result assignment and retest.",
        "evidence_ids": [],
        "edits": [
            {
                "path": PATH.value,
                "expected_sha256": digest,
                "operations": [
                    {
                        "old_fragment": "    Result = 2;",
                        "replacement": replacement,
                    }
                ],
            }
        ],
        "verification_only": False,
    }


def _repair_request(content: str = UPDATED) -> ModelRequest:
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    state = json.dumps(
        {
            "source_context": [
                {"path": PATH.value, "sha256": digest, "content": content},
            ]
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return ModelRequest(
        request_id="repair-task-1",
        segments=(
            ContextSegment("repair-policy", ContextSegmentKind.SYSTEM_POLICY, "Repair safely."),
            ContextSegment("repair-state", ContextSegmentKind.TASK_STATE, state),
            ContextSegment("repair-goal", ContextSegmentKind.USER_GOAL, "Fix the module."),
        ),
        output_schema=_corrective_schema(),
        budget=ContextBudget(max_structured_output_chars=32_768),
    )


@pytest.mark.asyncio
async def test_repair_patch_adapter_exposes_compact_schema_and_preserves_usage() -> None:
    digest = hashlib.sha256(UPDATED.encode("utf-8")).hexdigest()
    usage = ModelUsage(
        input_tokens=100,
        output_tokens=12,
        total_tokens=112,
        cost_usd=0.01,
    )
    inner = ScriptedModel(
        (
            ScriptedStep(
                response=RawModelResponse(
                    ModelFinishReason.STOP,
                    structured_output_json=json.dumps(_patch_payload(digest=digest)),
                    usage=usage,
                    provider_request_id="provider-repair-1",
                )
            ),
        )
    )
    request = _repair_request()
    original_schema = request.output_schema
    assert original_schema is not None
    original_expanded = original_schema.to_json_schema()

    result = await RepairPatchModelGateway(inner).invoke(request)

    assert result.succeeded
    assert result.usage == usage
    assert result.provider_request_id == "provider-repair-1"
    assert result.structured_output_json is not None
    translated = json.loads(result.structured_output_json)
    assert translated["edits"] == [
        {
            "path": PATH.value,
            "expected_sha256": digest,
            "content": REPAIRED,
        }
    ]
    assert len(inner.received_requests) == 1
    provider_request = inner.received_requests[0]
    assert provider_request.budget.max_structured_output_chars == 32_768
    schema = provider_request.output_schema
    assert schema is not None
    expanded = schema.to_json_schema()
    properties = cast(dict[str, object], expanded["properties"])
    original_properties = cast(dict[str, object], original_expanded["properties"])
    assert expanded["type"] == original_expanded["type"]
    assert expanded["required"] == original_expanded["required"]
    assert expanded["additionalProperties"] == original_expanded["additionalProperties"]
    for name, original_property in original_properties.items():
        if name != "edits":
            assert properties[name] == original_property
    edits = cast(dict[str, object], properties["edits"])
    assert edits["maxItems"] == 12
    item_schema = cast(dict[str, object], edits["items"])
    patch_properties = cast(dict[str, object], item_schema["properties"])
    assert set(patch_properties) == {"path", "expected_sha256", "operations"}
    assert "content" not in json.dumps(expanded, sort_keys=True)


@pytest.mark.asyncio
async def test_repair_patch_adapter_rejects_stale_patch_before_retry_controller() -> None:
    stale = "0" * 64
    inner = ScriptedModel(
        (
            ScriptedStep(
                response=RawModelResponse(
                    ModelFinishReason.STOP,
                    structured_output_json=json.dumps(_patch_payload(digest=stale)),
                )
            ),
        )
    )

    result = await RepairPatchModelGateway(inner).invoke(_repair_request())

    assert not result.succeeded
    assert result.failure is not None
    assert result.failure.kind is ModelFailureKind.MALFORMED_OUTPUT
    assert "stale or fabricated" in result.failure.message


@pytest.mark.asyncio
async def test_orchestrator_retries_materialized_repair_patch() -> None:
    workspace = FakeWorkspace()
    tools = SequencedCheckTools(
        workspace,
        [
            _success_check(),
            _failed_check(),
            _success_check(),
            _success_check(),
        ],
    )
    state, plan = _state_and_plan()
    digest = hashlib.sha256(UPDATED.encode("utf-8")).hexdigest()
    inner = ScriptedModel(
        (
            ScriptedStep(
                response=RawModelResponse(
                    ModelFinishReason.STOP,
                    structured_output_json=json.dumps(_patch_payload(digest=digest)),
                )
            ),
        )
    )
    controller = RetryController(RepairPatchModelGateway(inner))

    result = await RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        controller,
    ).run(
        state,
        plan,
        (_edit(),),
        now=lambda: NOW,
    )

    assert result.decision is OrchestrationDecision.COMPLETED
    assert len(result.state.attempts) == 2
    assert workspace.read_bytes(WorkspacePath(PATH.value)).decode("utf-8") == REPAIRED
    assert len(inner.received_requests) == 1
    provider_output_schema = inner.received_requests[0].output_schema
    assert provider_output_schema is not None
    assert "content" not in json.dumps(provider_output_schema.to_json_schema(), sort_keys=True)
