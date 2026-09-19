from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import cast

import pytest

from agent._planner_context import build_planner_request
from agent._planner_decode import _discovery_evidence_refs
from agent._planner_parse import _validate_ambiguity_resolution
from agent._planner_tools import _source_path_argument
from agent._planner_types import (
    ExpectedMutationClass,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlannerAmbiguityError,
    PlannerBudget,
    PlannerValidationError,
    PlanStep,
    PlanStepKind,
    VerificationStep,
)
from agent._planner_validate import (
    _is_broad,
    _resource_class,
    _validate_resource_capability_kinds,
    validate_plan_semantics,
)
from agent.discovery import (
    DISCOVERY_SCHEMA_VERSION,
    DiscoveryBundle,
    DiscoveryCandidate,
    DiscoveryProvenance,
    DiscoverySnippet,
    DiscoverySourceKind,
)
from agent.state import AcceptanceCriterion, TaskState, VerificationKind
from tools.onec import (
    Capability,
    CapabilityManifest,
    CapabilityName,
    MutationEffect,
    OneCTools,
    SourcePath,
)

NOW = "2026-08-14T03:00:00Z"


def _effects() -> dict[CapabilityName, MutationEffect]:
    return {
        CapabilityName.SEARCH_CODE: MutationEffect.READ_ONLY,
        CapabilityName.READ_TEXT: MutationEffect.READ_ONLY,
        CapabilityName.WRITE_TEXT: MutationEffect.WORKSPACE,
        CapabilityName.DUMP_OBJECTS: MutationEffect.WORKSPACE,
        CapabilityName.LOAD_CHANGES: MutationEffect.INFOBASE,
        CapabilityName.CHECK_CONFIGURATION: MutationEffect.READ_ONLY,
        CapabilityName.UPDATE_DATABASE: MutationEffect.INFOBASE,
        CapabilityName.RUN_TEST: MutationEffect.INFOBASE,
    }


def _source_plan(
    *,
    goal: str = "Ensure posting calculates the correct total",
    include_write: bool = True,
    enterprise: bool = True,
    rationale: str = "Change only the discovered source.",
) -> Plan:
    resource = PlannedResource(
        "r1",
        PlannedResourceKind.SOURCE_PATH,
        "CommonModules/Calculation/Ext/Module.bsl",
        True,
        "Direct discovery match.",
        ("evidence-1",),
    )
    steps: list[PlanStep] = []
    if include_write:
        steps.append(
            PlanStep(
                "edit",
                PlanStepKind.IMPLEMENTATION,
                "Apply the narrow source edit.",
                ("r1",),
                (CapabilityName.WRITE_TEXT,),
                (),
                True,
            )
        )
    steps.append(
        PlanStep(
            "load",
            PlanStepKind.IMPLEMENTATION,
            "Load the edited source.",
            ("r1",),
            (CapabilityName.LOAD_CHANGES,),
            (("edit",) if include_write else ()),
            True,
        )
    )
    if enterprise:
        criteria = (
            AcceptanceCriterion(
                "criterion-enterprise",
                1,
                "Posting produces the expected calculated total.",
                VerificationKind.ENTERPRISE,
            ),
        )
        verifications = (
            VerificationStep(
                "verify-enterprise",
                VerificationKind.ENTERPRISE,
                "Verify the business outcome.",
                ("r1",),
                ("criterion-enterprise",),
                CapabilityName.RUN_TEST,
            ),
        )
        required = (
            *((CapabilityName.WRITE_TEXT,) if include_write else ()),
            CapabilityName.LOAD_CHANGES,
            CapabilityName.RUN_TEST,
        )
    else:
        criteria = (
            AcceptanceCriterion(
                "criterion-static",
                1,
                "The source remains statically valid.",
                VerificationKind.STATIC,
            ),
        )
        verifications = (
            VerificationStep(
                "verify-static",
                VerificationKind.STATIC,
                "Inspect the changed source.",
                ("r1",),
                ("criterion-static",),
                CapabilityName.CHECK_CONFIGURATION,
            ),
        )
        required = (
            *((CapabilityName.WRITE_TEXT,) if include_write else ()),
            CapabilityName.LOAD_CHANGES,
            CapabilityName.CHECK_CONFIGURATION,
        )
    return Plan(
        "plan-round2",
        1,
        "task-round2",
        goal,
        rationale,
        PlanChangeClass.CODE_ONLY,
        ExpectedMutationClass.SOURCE_EDIT,
        (resource,),
        tuple(steps),
        required,
        (),
        (),
        (),
        verifications,
        criteria,
        ("evidence-1",),
    )


def _bundle(
    *,
    candidates: tuple[DiscoveryCandidate, ...] = (),
    snippets: tuple[DiscoverySnippet, ...] = (),
    truncated: bool = False,
    truncation_reasons: tuple[str, ...] = (),
) -> DiscoveryBundle:
    return DiscoveryBundle(
        DISCOVERY_SCHEMA_VERSION,
        "goal",
        ("term",),
        candidates,
        snippets,
        (),
        (),
        (),
        sum(len(item.text) for item in snippets),
        1,
        truncated,
        truncation_reasons,
    )


def _snippet(snippet_id: str, path: str) -> DiscoverySnippet:
    source = SourcePath(path)
    return DiscoverySnippet(
        snippet_id,
        DiscoverySourceKind.SOURCE,
        f"evidence for {path}",
        DiscoveryProvenance(
            "fixture",
            "434ebb2e",
            path,
            sha256="a" * 64,
            line_start=1,
            line_end=1,
        ),
        "direct match",
        source,
        None,
    )


class _ContextTools:
    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            (
                _cap(CapabilityName.SEARCH_CODE, MutationEffect.READ_ONLY),
                _cap(CapabilityName.READ_TEXT, MutationEffect.READ_ONLY),
            )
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


def test_source_edit_requires_actual_write_before_load() -> None:
    with pytest.raises(PlannerValidationError, match="requires write_text"):
        validate_plan_semantics(_source_plan(include_write=False), _effects())


@pytest.mark.parametrize(
    "resource",
    [
        PlannedResource(
            "form",
            PlannedResourceKind.CONFIGURATION_TARGET,
            "CommonForm.Main",
            True,
            "form",
            ("evidence-1",),
        ),
        PlannedResource(
            "form",
            PlannedResourceKind.SOURCE_PATH,
            "CommonForms/Main/Ext/Form.xml",
            True,
            "form",
            ("evidence-1",),
        ),
    ],
)
def test_standalone_common_forms_classify_as_form(resource: PlannedResource) -> None:
    assert _resource_class(resource) is PlanChangeClass.FORM


def test_runtime_code_goal_requires_enterprise_by_default() -> None:
    with pytest.raises(PlannerValidationError, match="Enterprise"):
        validate_plan_semantics(_source_plan(enterprise=False), _effects())


def test_external_assertion_plan_can_use_static_verification() -> None:
    plan = _source_plan(
        goal="Formatting only: normalize whitespace in this module",
        enterprise=False,
    )
    validate_plan_semantics(plan, _effects())


@pytest.mark.parametrize("native_name", ["files_search", "files_read", "load_objects"])
def test_native_mcp_vocabulary_is_rejected(native_name: str) -> None:
    plan = _source_plan(rationale=f"Use {native_name} to locate the target.")
    with pytest.raises(PlannerValidationError, match="native provider/MCP"):
        validate_plan_semantics(plan, _effects())


@pytest.mark.parametrize(
    "reference",
    [
        "Extensions/Vendor/Configuration.xml",
        "Configuration.Configuration",
    ],
)
def test_configuration_roots_are_broad(reference: str) -> None:
    assert _is_broad(reference)


def test_invalid_follow_up_source_path_becomes_planner_validation_error() -> None:
    with pytest.raises(PlannerValidationError, match="safe portable source path"):
        _source_path_argument({"path": "../outside"}, "path")


def test_resource_capability_kind_rejects_write_text_on_configuration_target() -> None:
    resource = PlannedResource(
        "r1",
        PlannedResourceKind.CONFIGURATION_TARGET,
        "Catalog.Items",
        True,
        "Direct discovery match.",
        ("evidence-1",),
    )
    step = PlanStep(
        "edit",
        PlanStepKind.IMPLEMENTATION,
        "Edit metadata.",
        ("r1",),
        (CapabilityName.WRITE_TEXT,),
        (),
        True,
    )
    plan = cast(
        Plan,
        SimpleNamespace(resources=(resource,), implementation_steps=(step,)),
    )
    with pytest.raises(PlannerValidationError, match="does not accept resource kind"):
        _validate_resource_capability_kinds(plan)


@pytest.mark.parametrize(
    "capability",
    [
        CapabilityName.WRITE_TEXT,
        CapabilityName.LOAD_CHANGES,
        CapabilityName.UPDATE_DATABASE,
    ],
)
def test_static_verification_rejects_mutating_capabilities(
    capability: CapabilityName,
) -> None:
    plan = _source_plan(
        goal="Formatting only: normalize whitespace",
        enterprise=False,
    )
    verification = replace(plan.verification_steps[0], capability=capability)
    base_required = tuple(
        item
        for item in plan.required_capabilities
        if item is not CapabilityName.CHECK_CONFIGURATION
    )
    required = base_required if capability in base_required else base_required + (capability,)
    modified = replace(
        plan,
        verification_steps=(verification,),
        required_capabilities=required,
    )
    with pytest.raises(PlannerValidationError, match="cannot use mutating or platform"):
        validate_plan_semantics(modified, _effects())


@pytest.mark.parametrize(
    "capability",
    [
        CapabilityName.READ_ONLY_QUERY,
        CapabilityName.READ_EVENT_LOG,
    ],
)
def test_runtime_diagnostics_are_planning_follow_up_only(
    capability: CapabilityName,
) -> None:
    plan = _source_plan()
    diagnostic_step = PlanStep(
        "runtime-diagnostic",
        PlanStepKind.IMPLEMENTATION,
        "Inspect bounded runtime evidence.",
        (),
        (capability,),
        ("load",),
        False,
    )
    modified = replace(
        plan,
        implementation_steps=(*plan.implementation_steps, diagnostic_step),
        required_capabilities=(*plan.required_capabilities, capability),
    )
    effects = _effects()
    effects[capability] = MutationEffect.READ_ONLY

    with pytest.raises(PlannerValidationError, match="planning follow-up evidence only"):
        validate_plan_semantics(modified, effects)


def test_planner_context_discloses_omitted_discovery_evidence() -> None:
    first = _snippet("evidence-1", "CommonModules/A/Ext/Module.bsl")
    second = _snippet("evidence-2", "CommonModules/B/Ext/Module.bsl")
    discovery = _bundle(
        snippets=(first, second),
        truncated=True,
        truncation_reasons=("max snippets reached",),
    )
    state = TaskState.create(
        task_id="task-context",
        goal="goal",
        created_at=NOW,
    )
    request = build_planner_request(
        state=state,
        discovery=discovery,
        tools=cast(OneCTools, _ContextTools()),
        follow_up=(),
        turn=1,
        budget=PlannerBudget(max_initial_evidence_segments=1),
    )
    bounds = next(item for item in request.segments if item.segment_id == "discovery-bounds")
    assert '"included_snippets":1' in bounds.content
    assert '"omitted_by_planner_budget":1' in bounds.content
    assert "max snippets reached" in bounds.content


def test_omitted_discovery_evidence_cannot_authorize_a_plan() -> None:
    first = _snippet("evidence-1", "CommonModules/A/Ext/Module.bsl")
    second = _snippet("evidence-2", "CommonModules/B/Ext/Module.bsl")
    refs = _discovery_evidence_refs(
        _bundle(snippets=(first, second)),
        frozenset({"evidence-1"}),
    )
    assert set(refs) == {"evidence-1"}


def test_unrelated_follow_up_does_not_resolve_two_competing_candidates() -> None:
    candidate_a = DiscoveryCandidate(
        SourcePath("CommonModules/A/Ext/Module.bsl"),
        "main",
        None,
        10,
        ("match",),
        ("term",),
        0,
        True,
    )
    candidate_b = DiscoveryCandidate(
        SourcePath("CommonModules/B/Ext/Module.bsl"),
        "main",
        None,
        9,
        ("match",),
        ("term",),
        0,
        True,
    )
    plan = _source_plan()
    resource = replace(
        plan.resources[0],
        reference="CommonModules/C/Ext/Module.bsl",
        evidence_ids=("followup-c",),
    )
    modified = replace(
        plan,
        resources=(resource,),
        provenance_ids=("followup-c",),
    )
    with pytest.raises(PlannerAmbiguityError, match="unrelated"):
        _validate_ambiguity_resolution(
            modified,
            _bundle(candidates=(candidate_a, candidate_b)),
            {"followup-c": frozenset({"CommonModules/C/Ext/Module.bsl"})},
        )
