from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import cast

import pytest

from agent._planner_identity import expected_plan_id
from agent._planner_types import PlanningDecision
from agent.discovery import (
    DISCOVERY_SCHEMA_VERSION,
    DiscoveryBundle,
    DiscoveryCandidate,
    DiscoveryProvenance,
    DiscoverySnippet,
    DiscoverySourceKind,
)
from agent.planner import Planner
from agent.state import TaskState, TaskStatus
from integrations.llm import ScriptedModel, ScriptedStep
from tools.model import ModelFinishReason, RawModelResponse, RawToolCall
from tools.onec import (
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    MutationEffect,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    SearchMatch,
    SourcePath,
    TextSnapshot,
)

NOW = "2026-08-14T00:00:00Z"


class FakeTools:
    def __init__(self, *, run_test: bool = True) -> None:
        caps = [
            _cap(CapabilityName.SEARCH_CODE, MutationEffect.READ_ONLY),
            _cap(CapabilityName.READ_TEXT, MutationEffect.READ_ONLY),
            _cap(CapabilityName.WRITE_TEXT, MutationEffect.WORKSPACE),
            _cap(CapabilityName.LOAD_CHANGES, MutationEffect.INFOBASE),
            _cap(CapabilityName.CHECK_CONFIGURATION, MutationEffect.READ_ONLY),
        ]
        if run_test:
            caps.append(_cap(CapabilityName.RUN_TEST, MutationEffect.INFOBASE))
        self._manifest = CapabilityManifest(tuple(caps))
        self.searches: list[str] = []
        self.mutations: list[str] = []

    def capabilities(self) -> CapabilityManifest:
        return self._manifest

    async def search_code(
        self,
        query: str,
        controls: OperationControls,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del controls
        self.searches.append(query)
        path = SourcePath("CommonModules/Resolved/Ext/Module.bsl")
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=(SearchMatch(path, "Resolved", 1),),
        )

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls,
    ) -> OperationResult[TextSnapshot]:
        del controls
        text = "Procedure Resolved()\nEndProcedure\n"
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=TextSnapshot(
                path,
                text,
                hashlib.sha256(text.encode()).hexdigest(),
            ),
        )

    def __getattr__(self, name: str) -> object:
        if name in {
            "write_text",
            "dump_objects",
            "load_changes",
            "update_database",
            "run_test",
        }:
            self.mutations.append(name)
            raise AssertionError(f"planner executed mutation: {name}")
        raise AttributeError(name)


def _cap(name: CapabilityName, effect: MutationEffect) -> Capability:
    return Capability(
        name,
        True,
        effect,
        True,
        effect is not MutationEffect.READ_ONLY,
        True,
    )


def _tools(*, run_test: bool = True) -> tuple[OneCTools, FakeTools]:
    raw = FakeTools(run_test=run_test)
    return cast(OneCTools, raw), raw


def _state(goal: str | None = None) -> TaskState:
    return TaskState.create(
        task_id="task-24",
        goal=goal or ("When the user posts the fixture document, the field Итог must equal 42"),
        created_at=NOW,
    )


def _bundle(
    state: TaskState,
    *,
    path: str = "CommonModules/Calculation/Ext/Module.bsl",
    ambiguous: bool = False,
) -> DiscoveryBundle:
    source = SourcePath(path)
    target = ConfigurationTarget("CommonModule", "Calculation") if path.endswith(".bsl") else None
    snippet = DiscoverySnippet(
        "evidence-1",
        DiscoverySourceKind.SOURCE,
        "bounded source evidence",
        DiscoveryProvenance(
            "fixture",
            "434ebb2e",
            path,
            sha256="a" * 64,
            line_start=1,
            line_end=2,
        ),
        "direct match",
        source,
        target,
    )
    candidate = DiscoveryCandidate(
        source,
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


def _plan(
    state: TaskState,
    *,
    evidence: str = "evidence-1",
    path: str = "CommonModules/Calculation/Ext/Module.bsl",
    enterprise: bool = True,
) -> dict[str, object]:
    verification = "enterprise" if enterprise else "designer"
    verification_cap = "run_test" if enterprise else "check_configuration"
    return {
        "decision": "plan",
        "reason": "Use the smallest discovered source.",
        "plan": {
            "schema_version": 1,
            "plan_id": expected_plan_id(state.task_id, 1),
            "revision": 1,
            "task_id": state.task_id,
            "task_goal": state.goal,
            "rationale": "Change only the evidence-backed module.",
            "change_class": ("metadata" if path.endswith(".xml") else "code-only"),
            "expected_mutation": (
                "configuration-change" if path.endswith(".xml") else "source-edit"
            ),
            "resources": [
                {
                    "resource_id": "r1",
                    "kind": "source-path",
                    "reference": path,
                    "mutating": True,
                    "justification": "Direct discovery match.",
                    "evidence_ids": [evidence],
                }
            ],
            "implementation_steps": [
                {
                    "step_id": "edit",
                    "kind": "implementation",
                    "summary": "Apply the narrow source edit.",
                    "resource_ids": ["r1"],
                    "capabilities": ["write_text"],
                    "depends_on": [],
                    "mutates": True,
                },
                {
                    "step_id": "load",
                    "kind": "implementation",
                    "summary": "Load the edited resource before platform verification.",
                    "resource_ids": ["r1"],
                    "capabilities": ["load_changes"],
                    "depends_on": ["edit"],
                    "mutates": True,
                },
            ],
            "required_capabilities": ["write_text", "load_changes", verification_cap],
            "preconditions": ["The discovered source is current."],
            "risks": [],
            "unknowns": [],
            "verification_steps": [
                {
                    "verification_id": "accept",
                    "kind": verification,
                    "summary": "Verify the requested observable outcome.",
                    "resource_ids": ["r1"],
                    "criterion_ids": ["criterion-1"],
                    "capability": verification_cap,
                    **(
                        {
                            "acceptance": {
                                "name": "Verify calculated total",
                                "preconditions": [
                                    "The fixture document is open in disposable TEST."
                                ],
                                "steps": [
                                    {"step_id": "ready", "kind": "web-client-ready"},
                                    {
                                        "step_id": "value",
                                        "kind": "assert-field-value-equals",
                                        "target": "Итог",
                                        "expected": "42",
                                    },
                                ],
                                "screenshot_on_failure": True,
                            }
                        }
                        if enterprise
                        else {}
                    ),
                }
            ],
            "acceptance_criteria": [
                {
                    "criterion_id": "criterion-1",
                    "requirement": (
                        "Posting the fixture document produces the expected calculated total."
                    ),
                    "verification_kind": verification,
                }
            ],
            "provenance_ids": [evidence],
        },
    }


def _response(payload: Mapping[str, object]) -> RawModelResponse:
    return RawModelResponse(
        ModelFinishReason.STOP,
        structured_output_json=json.dumps(payload),
    )


@pytest.mark.asyncio
async def test_supported_bsl_task_produces_bounded_plan() -> None:
    state = _state()
    tools, raw = _tools()
    model = ScriptedModel((ScriptedStep(response=_response(_plan(state))),))
    result = await Planner(model, tools).plan(state, _bundle(state), now=NOW)
    assert result.decision is PlanningDecision.PLAN
    assert result.state.status is TaskStatus.EXECUTING
    assert result.plan is not None
    assert [item.reference for item in result.plan.resources] == [
        "CommonModules/Calculation/Ext/Module.bsl"
    ]
    assert raw.mutations == []
    assert {item.name for item in model.received_requests[0].tools} == {
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
    }


@pytest.mark.asyncio
async def test_ambiguous_and_missing_tasks_need_human() -> None:
    state = _state()
    tools, _ = _tools()
    ambiguous = await Planner(
        ScriptedModel((ScriptedStep(response=_response(_plan(state))),)),
        tools,
    ).plan(state, _bundle(state, ambiguous=True), now=NOW)
    assert ambiguous.state.status is TaskStatus.NEEDS_HUMAN

    missing_payload = {
        "decision": "needs-human",
        "reason": "The named object was not found.",
    }
    missing = await Planner(
        ScriptedModel((ScriptedStep(response=_response(missing_payload)),)),
        tools,
    ).plan(state, _bundle(state), now=NOW)
    assert missing.state.status is TaskStatus.NEEDS_HUMAN


@pytest.mark.asyncio
async def test_follow_up_search_can_resolve_ambiguity() -> None:
    state = _state()
    tools, raw = _tools()
    final = _plan(
        state,
        evidence="followup-call-1",
        path="CommonModules/Resolved/Ext/Module.bsl",
    )
    model = ScriptedModel(
        (
            ScriptedStep(
                response=RawModelResponse(
                    ModelFinishReason.TOOL_CALLS,
                    tool_calls=(RawToolCall("call-1", "search_code", '{"query":"Resolved"}'),),
                )
            ),
            ScriptedStep(response=_response(final)),
        )
    )
    result = await Planner(model, tools).plan(
        state,
        _bundle(state, ambiguous=True),
        now=NOW,
    )
    assert result.decision is PlanningDecision.PLAN
    assert raw.searches == ["Resolved"]
    assert raw.mutations == []


@pytest.mark.asyncio
async def test_mutating_or_native_model_tool_never_executes() -> None:
    state = _state()
    tools, raw = _tools()
    for name in ("write_text", "mcp.call_tool"):
        model = ScriptedModel(
            (
                ScriptedStep(
                    response=RawModelResponse(
                        ModelFinishReason.TOOL_CALLS,
                        tool_calls=(RawToolCall("c1", name, "{}"),),
                    )
                ),
            )
        )
        result = await Planner(model, tools).plan(state, _bundle(state), now=NOW)
        assert result.state.status is TaskStatus.BLOCKED
        assert raw.mutations == []


@pytest.mark.asyncio
async def test_unsupported_enterprise_capability_is_explicit() -> None:
    state = _state()
    tools, _ = _tools(run_test=False)
    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(_plan(state))),)),
        tools,
    ).plan(state, _bundle(state), now=NOW)
    assert result.decision is PlanningDecision.UNSUPPORTED
    assert result.state.status is TaskStatus.UNSUPPORTED
    assert "run_test" in result.reason


@pytest.mark.asyncio
async def test_explicit_source_only_task_does_not_require_browser_verification() -> None:
    state = _state("Source-only: comments only in the discovered module.")
    tools, raw = _tools()
    payload = _plan(state, enterprise=False)

    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.PLAN
    assert result.state.status is TaskStatus.EXECUTING
    assert result.plan is not None
    assert all(
        item.capability is not CapabilityName.RUN_TEST
        for item in result.plan.verification_steps
    )
    assert CapabilityName.RUN_TEST not in result.plan.required_capabilities
    assert raw.mutations == []



@pytest.mark.asyncio
async def test_behavioral_task_requires_enterprise_verification() -> None:
    state = _state()
    tools, _ = _tools()
    invalid = _plan(state, enterprise=False)
    result = await Planner(
        ScriptedModel(
            (
                ScriptedStep(response=_response(invalid)),
                ScriptedStep(response=_response(invalid)),
            )
        ),
        tools,
    ).plan(state, _bundle(state), now=NOW)
    assert result.state.status is TaskStatus.BLOCKED
    assert result.model_turns == 2
    assert "Enterprise" in result.reason


@pytest.mark.asyncio
async def test_over_broad_and_unrelated_evidence_are_rejected() -> None:
    state = _state("Change one configuration setting")
    tools, _ = _tools()
    broad = _plan(state, path="Configuration.xml", enterprise=False)
    broad_result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(broad)),)),
        tools,
    ).plan(state, _bundle(state, path="Configuration.xml"), now=NOW)
    assert broad_result.state.status is TaskStatus.BLOCKED
    assert "typed metadata request" in broad_result.reason

    regular = _state()
    other = _plan(regular, path="CommonModules/Other/Ext/Module.bsl")
    unrelated = await Planner(
        ScriptedModel((ScriptedStep(response=_response(other)),)),
        tools,
    ).plan(regular, _bundle(regular), now=NOW)
    assert unrelated.state.status is TaskStatus.BLOCKED
    assert "not linked" in unrelated.reason


@pytest.mark.asyncio
async def test_invalid_schema_never_enters_executable_state() -> None:
    state = _state()
    tools, _ = _tools()
    payload = _plan(state)
    payload["unexpected"] = True
    result = await Planner(
        ScriptedModel((ScriptedStep(response=_response(payload)),)),
        tools,
    ).plan(state, _bundle(state), now=NOW)
    assert result.state.status is TaskStatus.BLOCKED
    assert result.plan is None
