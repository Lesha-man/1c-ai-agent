from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from typing import cast

import pytest

from agent._planner_identity import canonical_plan_digest, expected_plan_id
from agent.discovery import (
    DISCOVERY_SCHEMA_VERSION,
    DiscoveryBundle,
    DiscoveryCandidate,
    DiscoveryProvenance,
    DiscoverySnippet,
    DiscoverySourceKind,
)
from agent.planner import MetadataPlanRequest, Planner, PlanningDecision
from agent.state import TaskState, TaskStatus
from integrations.llm import ScriptedModel, ScriptedStep
from tools.metadata import (
    AddAttributeRequest,
    MetadataAttestationResult,
    MetadataAttributeDefinition,
    MetadataAttributeType,
    MetadataCapability,
    MetadataCapabilityManifest,
    MetadataEditResult,
    MetadataOperationName,
    MetadataScalarKind,
    MetadataToolProvenance,
    MetadataTools,
)
from tools.model import ModelFinishReason, RawModelResponse
from tools.onec import (
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    MutationEffect,
    OneCTools,
    OperationControls,
    SourcePath,
)

NOW = "2026-08-15T00:00:00Z"
TARGET = ConfigurationTarget("Catalog", "GoldenItem")
SOURCE = SourcePath("Catalogs/GoldenItem.xml")
PROVENANCE = MetadataToolProvenance(
    "Nikolay-Shirokov/cc-1c-skills",
    "fddaca37e7ca1054be980e7438f2f71330540fd3",
    "meta-edit",
    ".claude/skills/meta-edit/scripts/meta-edit.ps1",
    "a" * 64,
)


class PlannerPlatformTools:
    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            (
                _cap(CapabilityName.DUMP_OBJECTS, MutationEffect.WORKSPACE, partial=True),
                _cap(CapabilityName.LOAD_CHANGES, MutationEffect.INFOBASE, partial=True),
                _cap(CapabilityName.CHECK_CONFIGURATION, MutationEffect.READ_ONLY),
                _cap(CapabilityName.UPDATE_DATABASE, MutationEffect.INFOBASE),
            )
        )


class PlannerMetadataTools:
    def __init__(self, scalar_types: tuple[MetadataScalarKind, ...] | None = None) -> None:
        self.scalar_types = scalar_types or (
            MetadataScalarKind.STRING,
            MetadataScalarKind.NUMBER,
            MetadataScalarKind.BOOLEAN,
        )

    def capabilities(self) -> MetadataCapabilityManifest:
        return MetadataCapabilityManifest(
            (
                MetadataCapability(
                    MetadataOperationName.ADD_ATTRIBUTE,
                    True,
                    ("Catalog", "Document"),
                    self.scalar_types,
                    provenance=PROVENANCE,
                ),
            )
        )

    async def add_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls,
    ) -> MetadataEditResult:
        del request, controls
        raise AssertionError("planner must never execute metadata mutation")

    async def attest_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls,
    ) -> MetadataAttestationResult:
        del request, controls
        raise AssertionError("planner must never execute metadata attestation")


def _cap(
    name: CapabilityName,
    effect: MutationEffect,
    *,
    partial: bool = False,
) -> Capability:
    return Capability(name, True, effect, partial, effect is not MutationEffect.READ_ONLY, True)


def _state() -> TaskState:
    return TaskState.create(
        task_id="task-metadata-planner",
        goal="Add a string NewField attribute to the existing GoldenItem catalog.",
        created_at=NOW,
    )


def _bundle(state: TaskState) -> DiscoveryBundle:
    snippet = DiscoverySnippet(
        "evidence-1",
        DiscoverySourceKind.SOURCE,
        "Existing catalog metadata target GoldenItem.",
        DiscoveryProvenance(
            "fixture",
            "golden-revision",
            SOURCE.value,
            sha256="b" * 64,
            line_start=1,
            line_end=2,
        ),
        "exact metadata target match",
        SOURCE,
        TARGET,
    )
    candidate = DiscoveryCandidate(
        SOURCE,
        "main",
        TARGET,
        10,
        ("exact metadata target match",),
        ("GoldenItem",),
        0,
        False,
    )
    return DiscoveryBundle(
        DISCOVERY_SCHEMA_VERSION,
        state.goal,
        ("GoldenItem", "NewField"),
        (candidate,),
        (snippet,),
        ("meta-edit",),
        (),
        (),
        len(snippet.text),
        16,
        False,
        (),
    )


def _payload(state: TaskState) -> dict[str, object]:
    return {
        "decision": "plan",
        "reason": "Use the exact discovered catalog target and typed metadata authoring capability.",
        "plan": {
            "schema_version": 1,
            "plan_id": expected_plan_id(state.task_id, 1),
            "revision": 1,
            "task_id": state.task_id,
            "task_goal": state.goal,
            "rationale": "Author one bounded attribute on the evidence-backed existing catalog.",
            "change_class": "metadata",
            "expected_mutation": "configuration-change",
            "resources": [
                {
                    "resource_id": "target",
                    "kind": "configuration-target",
                    "reference": TARGET.reference,
                    "mutating": True,
                    "justification": "Discovery identified the existing catalog exactly.",
                    "evidence_ids": ["evidence-1"],
                }
            ],
            "implementation_steps": [
                {
                    "step_id": "author",
                    "kind": "implementation",
                    "summary": "Materialize and author the exact existing metadata object.",
                    "resource_ids": ["target"],
                    "capabilities": ["dump_objects"],
                    "depends_on": [],
                    "mutates": True,
                },
                {
                    "step_id": "load",
                    "kind": "implementation",
                    "summary": "Partially load only the attested metadata source.",
                    "resource_ids": ["target"],
                    "capabilities": ["load_changes"],
                    "depends_on": ["author"],
                    "mutates": True,
                },
            ],
            "required_capabilities": [
                "dump_objects",
                "load_changes",
                "check_configuration",
                "update_database",
            ],
            "preconditions": ["The discovered catalog remains current."],
            "risks": ["Structural metadata requires database configuration update."],
            "unknowns": [],
            "verification_steps": [
                {
                    "verification_id": "designer",
                    "kind": "designer",
                    "summary": "Validate the resulting configuration structurally.",
                    "resource_ids": ["target"],
                    "criterion_ids": ["designer-clean"],
                    "capability": "check_configuration",
                },
                {
                    "verification_id": "database",
                    "kind": "database",
                    "summary": "Require authoritative database configuration update evidence.",
                    "resource_ids": ["target"],
                    "criterion_ids": ["database-updated"],
                    "capability": "update_database",
                },
            ],
            "acceptance_criteria": [
                {
                    "criterion_id": "designer-clean",
                    "requirement": "The resulting 1C configuration is structurally valid.",
                    "verification_kind": "designer",
                },
                {
                    "criterion_id": "database-updated",
                    "requirement": "The database configuration contains the structural metadata change.",
                    "verification_kind": "database",
                },
            ],
            "provenance_ids": ["evidence-1"],
            "metadata_requests": [
                {
                    "operation": "add_attribute",
                    "target": {"object_type": "Catalog", "name": "GoldenItem"},
                    "attribute": {
                        "name": "NewField",
                        "value_type": {"kind": "string", "string_length": 50},
                    },
                }
            ],
        },
    }


def _model(payload: dict[str, object]) -> ScriptedModel:
    response = RawModelResponse(
        ModelFinishReason.STOP,
        structured_output_json=json.dumps(payload),
    )
    return ScriptedModel(
        (
            ScriptedStep(response=response),
            ScriptedStep(response=response),
        )
    )


@pytest.mark.asyncio
async def test_planner_binds_typed_metadata_request_and_opaque_manifest_context() -> None:
    state = _state()
    model = _model(_payload(state))
    platform = cast(OneCTools, PlannerPlatformTools())
    metadata = cast(MetadataTools, PlannerMetadataTools())

    result = await Planner(model, platform, metadata_tools=metadata).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.PLAN
    assert result.state.status is TaskStatus.EXECUTING
    assert result.plan is not None
    assert result.plan.metadata_requests == (
        MetadataPlanRequest(
            MetadataOperationName.ADD_ATTRIBUTE,
            AddAttributeRequest(
                TARGET,
                MetadataAttributeDefinition("NewField", MetadataAttributeType.string(50)),
            ),
        ),
    )
    assert CapabilityName.LOAD_CHANGES in result.plan.required_capabilities
    context = {
        segment.segment_id: segment.content for segment in model.received_requests[0].segments
    }
    metadata_context = context["metadata-capabilities"]
    assert PROVENANCE.attestation_id in metadata_context
    assert PROVENANCE.revision not in metadata_context
    assert PROVENANCE.skill_id not in metadata_context
    assert PROVENANCE.script_path not in metadata_context
    assert model.received_requests[0].tools == ()


@pytest.mark.asyncio
async def test_planner_rejects_metadata_request_without_metadata_tools() -> None:
    state = _state()
    result = await Planner(
        _model(_payload(state)),
        cast(OneCTools, PlannerPlatformTools()),
    ).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.UNSUPPORTED
    assert result.state.status is TaskStatus.UNSUPPORTED
    assert "no metadata tools" in result.reason


@pytest.mark.asyncio
async def test_planner_rejects_unsupported_metadata_scalar_type() -> None:
    state = _state()
    result = await Planner(
        _model(_payload(state)),
        cast(OneCTools, PlannerPlatformTools()),
        metadata_tools=cast(
            MetadataTools,
            PlannerMetadataTools((MetadataScalarKind.BOOLEAN,)),
        ),
    ).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.UNSUPPORTED
    assert result.state.status is TaskStatus.UNSUPPORTED
    assert "scalar type 'string' is unsupported" in result.reason


@pytest.mark.asyncio
async def test_planner_blocks_metadata_request_target_drift() -> None:
    state = _state()
    payload = deepcopy(_payload(state))
    plan = cast(dict[str, object], payload["plan"])
    requests = cast(list[dict[str, object]], plan["metadata_requests"])
    requests[0]["target"] = {"object_type": "Catalog", "name": "OtherCatalog"}

    result = await Planner(
        _model(payload),
        cast(OneCTools, PlannerPlatformTools()),
        metadata_tools=cast(MetadataTools, PlannerMetadataTools()),
    ).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.BLOCKED
    assert result.state.status is TaskStatus.BLOCKED
    assert "must exactly match one mutating configuration target" in result.reason


@pytest.mark.asyncio
async def test_planner_blocks_metadata_plan_without_typed_request() -> None:
    state = _state()
    payload = deepcopy(_payload(state))
    plan = cast(dict[str, object], payload["plan"])
    plan["metadata_requests"] = []

    result = await Planner(
        _model(payload),
        cast(OneCTools, PlannerPlatformTools()),
        metadata_tools=cast(MetadataTools, PlannerMetadataTools()),
    ).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.BLOCKED
    assert "exactly one typed metadata request" in result.reason


@pytest.mark.asyncio
async def test_planner_blocks_metadata_plan_without_authorized_partial_load() -> None:
    state = _state()
    payload = deepcopy(_payload(state))
    plan = cast(dict[str, object], payload["plan"])
    steps = cast(list[dict[str, object]], plan["implementation_steps"])
    plan["implementation_steps"] = [item for item in steps if item["step_id"] != "load"]
    required = cast(list[str], plan["required_capabilities"])
    plan["required_capabilities"] = [item for item in required if item != "load_changes"]

    result = await Planner(
        _model(payload),
        cast(OneCTools, PlannerPlatformTools()),
        metadata_tools=cast(MetadataTools, PlannerMetadataTools()),
    ).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.BLOCKED
    assert "partial-load implementation step" in result.reason


@pytest.mark.asyncio
async def test_planner_blocks_unresolved_metadata_target_discovery() -> None:
    state = _state()
    payload = deepcopy(_payload(state))
    plan = cast(dict[str, object], payload["plan"])
    resources = cast(list[dict[str, object]], plan["resources"])
    resources[0]["evidence_ids"] = []
    resources[0]["discovery_step_id"] = "author"

    result = await Planner(
        _model(payload),
        cast(OneCTools, PlannerPlatformTools()),
        metadata_tools=cast(MetadataTools, PlannerMetadataTools()),
    ).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.BLOCKED
    assert result.state.status is TaskStatus.BLOCKED


@pytest.mark.asyncio
async def test_metadata_request_is_bound_into_canonical_plan_digest() -> None:
    state = _state()
    result = await Planner(
        _model(_payload(state)),
        cast(OneCTools, PlannerPlatformTools()),
        metadata_tools=cast(MetadataTools, PlannerMetadataTools()),
    ).plan(state, _bundle(state), now=NOW)
    assert result.plan is not None
    original = result.plan
    changed_request = MetadataPlanRequest(
        MetadataOperationName.ADD_ATTRIBUTE,
        AddAttributeRequest(
            TARGET,
            MetadataAttributeDefinition("DifferentField", MetadataAttributeType.string(50)),
        ),
    )
    changed = replace(original, metadata_requests=(changed_request,))

    assert canonical_plan_digest(original) != canonical_plan_digest(changed)
