from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import cast

import pytest

from agent._planner_decode_items import decode_criteria
from agent._planner_identity import expected_plan_id
from agent._planner_state import enter_planning
from agent._planner_types import PlannerValidationError, PlanningDecision
from agent.discovery import (
    DISCOVERY_SCHEMA_VERSION,
    DiscoveryBundle,
    DiscoveryCandidate,
    DiscoveryProvenance,
    DiscoverySnippet,
    DiscoverySourceKind,
)
from agent.planner import Planner
from agent.state import (
    AcceptanceCriterion,
    AttemptStatus,
    Blocker,
    BlockerKind,
    MutationState,
    PlanRevision,
    TaskState,
    TaskStatus,
    ToolOutcome,
    ToolOutcomeStatus,
    VerificationKind,
)
from integrations.llm import ScriptedModel, ScriptedStep
from tools.model import (
    ModelFailure,
    ModelFailureKind,
    ModelFinishReason,
    ModelRetryability,
    RawModelResponse,
    RawToolCall,
)
from tools.onec import (
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    MutationEffect,
    OneCTools,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    Retryability,
    ResourceRef,
    SearchMatch,
    SourcePath,
    TextSnapshot,
)

T0 = "2026-08-14T00:00:00Z"
T1 = "2026-08-14T00:01:00Z"


class ReviewTools:
    def __init__(self, *, fail_read: bool = False) -> None:
        self._manifest = CapabilityManifest(
            (
                _cap(CapabilityName.SEARCH_CODE, MutationEffect.READ_ONLY),
                _cap(CapabilityName.READ_TEXT, MutationEffect.READ_ONLY),
                _cap(CapabilityName.WRITE_TEXT, MutationEffect.WORKSPACE),
                _cap(CapabilityName.LOAD_CHANGES, MutationEffect.INFOBASE),
                _cap(CapabilityName.CHECK_CONFIGURATION, MutationEffect.READ_ONLY),
                _cap(CapabilityName.RUN_TEST, MutationEffect.INFOBASE),
            )
        )
        self._fail_read = fail_read

    def capabilities(self) -> CapabilityManifest:
        return self._manifest

    async def search_code(
        self,
        query: str,
        controls: OperationControls,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del query, controls
        path = SourcePath("CommonModules/Resolved/Ext/Module.bsl")
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=(SearchMatch(path, "Resolved target", 3),),
        )

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls,
    ) -> OperationResult[TextSnapshot]:
        del controls
        if self._fail_read:
            return OperationResult(
                CapabilityName.READ_TEXT,
                OperationStatus.FAILED,
                0.0,
                OperationScope.partial((ResourceRef.from_source_path(path),)),
                failure=OperationFailure(
                    FailureKind.INVALID_INPUT,
                    "controlled read failure",
                    Retryability.NEVER,
                ),
            )
        content = "Procedure Resolved()\nEndProcedure\n"
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.partial((ResourceRef.from_source_path(path),)),
            value=TextSnapshot(
                path,
                content,
                hashlib.sha256(content.encode()).hexdigest(),
            ),
        )


def _cap(name: CapabilityName, effect: MutationEffect) -> Capability:
    return Capability(
        name,
        True,
        effect,
        True,
        effect is not MutationEffect.READ_ONLY,
        True,
    )


def _tools(*, fail_read: bool = False) -> OneCTools:
    return cast(OneCTools, ReviewTools(fail_read=fail_read))


def _state() -> TaskState:
    return TaskState.create(
        task_id="task-24-review",
        goal="When the user posts the document, the calculated total must be correct",
        created_at=T0,
    )


def _discovery(state: TaskState, *, ambiguous: bool = False) -> DiscoveryBundle:
    path = SourcePath("CommonModules/Calculation/Ext/Module.bsl")
    target = ConfigurationTarget("CommonModule", "Calculation")
    snippet = DiscoverySnippet(
        "evidence-1",
        DiscoverySourceKind.SOURCE,
        "bounded source evidence",
        DiscoveryProvenance(
            "fixture",
            "434ebb2e",
            path.value,
            sha256="a" * 64,
            line_start=1,
            line_end=2,
        ),
        "direct match",
        path,
        target,
    )
    candidate = DiscoveryCandidate(
        path,
        "main",
        target,
        10,
        ("direct match",),
        ("Calculation",),
        0,
        ambiguous,
    )
    return DiscoveryBundle(
        DISCOVERY_SCHEMA_VERSION,
        state.goal,
        ("Calculation",),
        (candidate,),
        (snippet,),
        (),
        (),
        (("multiple plausible resources remain",) if ambiguous else ()),
        len(snippet.text),
        8,
        False,
        (),
    )


def _plan(state: TaskState, *, evidence_id: str = "evidence-1") -> dict[str, object]:
    revision = len(state.plan_revisions) + 1
    return {
        "decision": "plan",
        "reason": "Use the smallest evidence-backed change.",
        "plan": {
            "schema_version": 1,
            "plan_id": expected_plan_id(state.task_id, revision),
            "revision": revision,
            "task_id": state.task_id,
            "task_goal": state.goal,
            "rationale": "Edit and load only the discovered module before verification.",
            "change_class": "code-only",
            "expected_mutation": "source-edit",
            "resources": [
                {
                    "resource_id": "resource-1",
                    "kind": "source-path",
                    "reference": "CommonModules/Calculation/Ext/Module.bsl",
                    "mutating": True,
                    "justification": "Direct discovery match.",
                    "evidence_ids": [evidence_id],
                }
            ],
            "implementation_steps": [
                {
                    "step_id": "edit-1",
                    "kind": "implementation",
                    "summary": "Edit the discovered module.",
                    "resource_ids": ["resource-1"],
                    "capabilities": ["write_text"],
                    "depends_on": [],
                    "mutates": True,
                },
                {
                    "step_id": "load-1",
                    "kind": "implementation",
                    "summary": "Load the edited module.",
                    "resource_ids": ["resource-1"],
                    "capabilities": ["load_changes"],
                    "depends_on": ["edit-1"],
                    "mutates": True,
                },
            ],
            "required_capabilities": [
                "write_text",
                "load_changes",
                "check_configuration",
                "run_test",
            ],
            "preconditions": [],
            "risks": [],
            "unknowns": [],
            "verification_steps": [
                {
                    "verification_id": "designer-1",
                    "kind": "designer",
                    "summary": "Validate configuration structure.",
                    "resource_ids": ["resource-1"],
                    "criterion_ids": ["criterion-designer"],
                    "capability": "check_configuration",
                },
                {
                    "verification_id": "enterprise-1",
                    "kind": "enterprise",
                    "summary": "Verify the user-visible result.",
                    "resource_ids": ["resource-1"],
                    "criterion_ids": ["criterion-enterprise"],
                    "capability": "run_test",
                },
            ],
            "acceptance_criteria": [
                {
                    "criterion_id": "criterion-designer",
                    "requirement": "The changed configuration remains valid in Designer.",
                    "verification_kind": "designer",
                },
                {
                    "criterion_id": "criterion-enterprise",
                    "requirement": "Posting the document produces the expected total.",
                    "verification_kind": "enterprise",
                },
            ],
            "provenance_ids": [evidence_id],
        },
    }


def _response(payload: dict[str, object]) -> RawModelResponse:
    return RawModelResponse(
        ModelFinishReason.STOP,
        structured_output_json=json.dumps(payload),
    )


@pytest.mark.asyncio
async def test_failed_read_cannot_authorize_requested_resource() -> None:
    state = _state()
    payload = _plan(state, evidence_id="followup-read-1")
    raw_plan = cast(dict[str, object], payload["plan"])
    resource = cast(list[dict[str, object]], raw_plan["resources"])[0]
    resource["reference"] = "CommonModules/Other/Ext/Module.bsl"
    model = ScriptedModel(
        (
            ScriptedStep(
                response=RawModelResponse(
                    ModelFinishReason.TOOL_CALLS,
                    tool_calls=(
                        RawToolCall(
                            "read-1",
                            CapabilityName.READ_TEXT.value,
                            '{"path":"CommonModules/Other/Ext/Module.bsl"}',
                        ),
                    ),
                )
            ),
            ScriptedStep(response=_response(payload)),
        )
    )

    result = await Planner(model, _tools(fail_read=True)).plan(
        state,
        _discovery(state, ambiguous=True),
        now=T1,
    )

    assert result.state.status is TaskStatus.BLOCKED
    assert "not linked" in result.reason


@pytest.mark.asyncio
async def test_platform_verification_requires_semantic_capability() -> None:
    state = _state()
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    verifications = cast(list[dict[str, object]], raw_plan["verification_steps"])
    enterprise = next(item for item in verifications if item["kind"] == "enterprise")
    enterprise.pop("capability")
    cast(list[str], raw_plan["required_capabilities"]).remove("run_test")

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        _tools(),
    ).plan(state, _discovery(state), now=T1)

    assert result.state.status is TaskStatus.BLOCKED
    assert "enterprise verification requires semantic capability run_test" in result.reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("capability", "mutates"),
    [("read_text", True), ("write_text", False)],
)
async def test_step_mutation_flag_matches_runtime_manifest(
    capability: str,
    mutates: bool,
) -> None:
    state = _state()
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    edit = cast(list[dict[str, object]], raw_plan["implementation_steps"])[0]
    edit["capabilities"] = [capability]
    edit["mutates"] = mutates
    required = cast(list[str], raw_plan["required_capabilities"])
    required[0] = capability

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        _tools(),
    ).plan(state, _discovery(state), now=T1)

    assert result.state.status is TaskStatus.BLOCKED
    assert "mutates flag contradicts semantic capability effects" in result.reason


@pytest.mark.asyncio
async def test_discovery_bundle_must_match_current_goal() -> None:
    state = _state()
    model = ScriptedModel((ScriptedStep(response=_response(_plan(state))),))
    stale = replace(_discovery(state), task_goal="A different task goal")

    result = await Planner(model, _tools()).plan(state, stale, now=T1)

    assert result.state.status is TaskStatus.BLOCKED
    assert model.received_requests == ()


@pytest.mark.asyncio
async def test_blank_decision_reason_fails_closed() -> None:
    state = _state()
    result = await Planner(
        ScriptedModel(
            (
                ScriptedStep(
                    response=_response({"decision": "needs-human", "reason": ""})
                ),
            )
        ),
        _tools(),
    ).plan(state, _discovery(state), now=T1)

    assert result.decision is PlanningDecision.BLOCKED
    assert result.state.status is TaskStatus.BLOCKED
    assert "reason must be non-empty" in result.reason


@pytest.mark.asyncio
async def test_written_resource_must_be_loaded_before_platform_verification() -> None:
    state = _state()
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    steps = cast(list[dict[str, object]], raw_plan["implementation_steps"])
    raw_plan["implementation_steps"] = [steps[0]]
    cast(list[str], raw_plan["required_capabilities"]).remove("load_changes")

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        _tools(),
    ).plan(state, _discovery(state), now=T1)

    assert result.state.status is TaskStatus.BLOCKED
    assert "loaded by a later load_changes" in result.reason


@pytest.mark.asyncio
async def test_native_tool_name_in_criterion_is_rejected() -> None:
    state = _state()
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    criteria = cast(list[dict[str, object]], raw_plan["acceptance_criteria"])
    criteria[1]["requirement"] = "mcp.call_tool returns the expected business value."

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        _tools(),
    ).plan(state, _discovery(state), now=T1)

    assert result.state.status is TaskStatus.BLOCKED
    assert "native provider/MCP tool" in result.reason


def test_replanning_preserves_optional_criterion_status() -> None:
    state = replace(
        _state(),
        acceptance_criteria=(
            AcceptanceCriterion(
                criterion_id="criterion-enterprise",
                revision=1,
                requirement="Posting the document produces the expected total.",
                verification_kind=VerificationKind.ENTERPRISE,
                required=False,
            ),
        ),
    )

    decoded = decode_criteria(
        [
            {
                "criterion_id": "criterion-enterprise",
                "requirement": "Posting the document still produces the expected total.",
                "verification_kind": "enterprise",
            }
        ],
        state,
    )

    assert decoded[0].revision == 2
    assert decoded[0].required is False


@pytest.mark.asyncio
async def test_platform_verification_binds_to_matching_criterion_kind() -> None:
    state = _state()
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    verifications = cast(list[dict[str, object]], raw_plan["verification_steps"])
    enterprise = next(item for item in verifications if item["kind"] == "enterprise")
    enterprise["criterion_ids"] = ["criterion-designer"]

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        _tools(),
    ).plan(state, _discovery(state), now=T1)

    assert result.state.status is TaskStatus.BLOCKED
    assert "verification kind" in result.reason


@pytest.mark.asyncio
async def test_deferred_discovery_step_must_name_its_resource() -> None:
    state = _state()
    payload = _plan(state)
    raw_plan = cast(dict[str, object], payload["plan"])
    resource = cast(list[dict[str, object]], raw_plan["resources"])[0]
    resource["evidence_ids"] = []
    resource["discovery_step_id"] = "discover-1"
    steps = cast(list[dict[str, object]], raw_plan["implementation_steps"])
    steps.insert(
        0,
        {
            "step_id": "discover-1",
            "kind": "discovery",
            "summary": "Resolve the target before editing.",
            "resource_ids": [],
            "capabilities": ["read_text"],
            "depends_on": [],
            "mutates": False,
        },
    )
    steps[1]["depends_on"] = ["discover-1"]
    cast(list[str], raw_plan["required_capabilities"]).append("read_text")

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        _tools(),
    ).plan(state, _discovery(state), now=T1)

    assert result.state.status is TaskStatus.BLOCKED
    assert "explicitly reference the resource" in result.reason


def test_attempt_bearing_task_cannot_reenter_issue24_planner() -> None:
    state = _state().transition(TaskStatus.PLANNING, updated_at=T0)
    state = state.add_plan_revision(
        PlanRevision(1, expected_plan_id(state.task_id, 1), T0, "Initial plan"),
        updated_at=T0,
    ).transition(TaskStatus.EXECUTING, updated_at=T0)
    state = state.start_attempt(attempt_id="attempt-1", plan_revision=1, started_at=T0)
    unknown = ToolOutcome(
        operation_id="load-1",
        capability=CapabilityName.LOAD_CHANGES,
        status=ToolOutcomeStatus.UNKNOWN,
        mutation_state=MutationState.UNKNOWN,
        recorded_at=T1,
        failure_kind=FailureKind.UNKNOWN_STATE,
        retryability=Retryability.AFTER_RECONCILIATION,
        diagnostic="mutation may have started before the result was lost",
    )
    state = state.finish_attempt(
        attempt_id="attempt-1",
        finished_at=T1,
        status=AttemptStatus.UNKNOWN,
        tool_outcomes=(unknown,),
        failure_diagnosis="reconciliation required",
    ).transition(
        TaskStatus.BLOCKED,
        updated_at=T1,
        blocker=Blocker(BlockerKind.SAFETY_BOUNDARY, "Reconciliation required."),
    )

    with pytest.raises(PlannerValidationError, match="attempt-bearing"):
        enter_planning(state, now=T1)


@pytest.mark.asyncio
async def test_model_failure_classification_and_cancellation_are_preserved() -> None:
    state = _state()
    timeout = ModelFailure.normalized(ModelFailureKind.TIMEOUT, "provider timeout")
    timed_out = await Planner(
        ScriptedModel((ScriptedStep(failure=timeout),)),
        _tools(),
    ).plan(state, _discovery(state), now=T1)

    assert timed_out.state.status is TaskStatus.BLOCKED
    assert timed_out.model_failure is not None
    assert timed_out.model_failure.kind is ModelFailureKind.TIMEOUT
    assert timed_out.model_failure.retryability is ModelRetryability.SAFE

    cancelled = ModelFailure.normalized(ModelFailureKind.CANCELLED, "cancelled")
    cancelled_result = await Planner(
        ScriptedModel((ScriptedStep(failure=cancelled),)),
        _tools(),
    ).plan(state, _discovery(state), now=T1)

    assert cancelled_result.decision is PlanningDecision.CANCELLED
    assert cancelled_result.state.status is TaskStatus.CANCELLED
    assert cancelled_result.model_failure is not None
    assert cancelled_result.model_failure.kind is ModelFailureKind.CANCELLED
