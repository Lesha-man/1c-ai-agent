from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, cast

from tools.acceptance import AcceptanceScenario, AcceptanceStepKind
from tools.metadata import MetadataCapabilityManifest
from tools.onec import CapabilityName, ConfigurationTarget, MutationEffect, SourcePath

from ._planner_decode import EvidenceRefs, decode_plan
from ._planner_schema import planner_parse_schema
from ._planner_types import (
    Plan,
    PlanChangeClass,
    PlannedResourceKind,
    PlannerAmbiguityError,
    PlannerValidationError,
    PlanningDecision,
)
from ._planner_validate import validate_plan_semantics
from .discovery import DiscoveryBundle, resolve_source_resource
from .form_intent import FormPlanIntent, validate_form_plan
from .planned_acceptance import PlannedEnterpriseVerification
from .state import TaskState, VerificationKind

_AMBIGUITY_MARKERS = (
    "ambiguous",
    "multiple plausible",
    "several plausible",
    "similarly named",
    "неоднознач",
    "несколько возмож",
)
_CODE_ONLY_EXECUTOR_IMPLEMENTATION_CAPABILITIES = frozenset(
    {CapabilityName.WRITE_TEXT, CapabilityName.LOAD_CHANGES}
)
_BROWSER_OBJECT_TYPES = frozenset({"Catalog", "Document"})
_PERSISTED_STATE_MARKERS = (
    "persisted in the database",
    "stored in the database",
    "saved in the database",
    "persisted business state",
    "after reopening",
    "after re-opening",
    "when reopened",
    "when re-opened",
    "after reload",
    "after restarting",
    "after restart",
    "opened again",
    "open again",
    "still exists",
    "continues to exist",
    "сохранено в базе",
    "сохраняется в базе",
    "записано в базе",
    "после повторного открытия",
    "при повторном открытии",
    "после перезагрузки",
    "после перезапуска",
    "существует после",
    "остаётся после",
    "остается после",
)
_PERSISTED_STATE_PATTERNS = (
    re.compile(
        r"\b(?:save|persist|store|write)\b[^.!?;\n]{0,64}"
        r"\b(?:catalog item|item|document|record|business object|transaction)\b"
    ),
    re.compile(
        r"\b(?:catalog item|item|document|record|business object|transaction)\b"
        r"[^.!?;\n]{0,64}\b(?:save|persist|store|write)\b"
    ),
    re.compile(
        r"\b(?:записать|записывать|сохранить|сохранять)\b[^.!?;\n]{0,64}"
        r"\b(?:документ\w*|элемент\w*|объект\w*|запис\w*|справочник\w*)\b"
    ),
)


def parse_planning_output(
    payload: str,
    *,
    state: TaskState,
    discovery: DiscoveryBundle,
    available_capabilities: frozenset[CapabilityName],
    capability_effects: Mapping[CapabilityName, MutationEffect],
    follow_up_evidence: EvidenceRefs,
    follow_up_content: Mapping[str, str] | None = None,
    initial_evidence_ids: frozenset[str] | None = None,
    metadata_manifest: MetadataCapabilityManifest | None = None,
    correction_form_context: Mapping[str, str] | None = None,
) -> tuple[PlanningDecision, str, Plan | None]:
    canonical = planner_parse_schema().validate_json(
        payload,
        max_chars=262_144,
    )
    root = cast(dict[str, Any], json.loads(canonical))
    try:
        decision = PlanningDecision(root["decision"])
    except ValueError as exc:
        raise PlannerValidationError(
            "documentation requests must be handled before final planning output parsing"
        ) from exc
    reason = cast(str, root["reason"])
    if not reason.strip():
        raise PlannerValidationError("planning decision reason must be non-empty")
    raw_plan = root.get("plan")
    if root.get("documentation_request") is not None:
        raise PlannerValidationError(
            "final planning decision cannot include a documentation request"
        )

    if decision is not PlanningDecision.PLAN:
        if raw_plan is not None:
            raise PlannerValidationError("non-plan decision cannot include a plan")
        return decision, reason, None
    if raw_plan is None:
        raise PlannerValidationError("plan decision requires plan payload")
    raw_plan = _canonicalize_corrected_form_plan_payload(
        cast(dict[str, Any], raw_plan),
        correction_form_context,
    )

    ambiguous = _has_unresolved_ambiguity(discovery)
    if ambiguous and not follow_up_evidence:
        raise PlannerAmbiguityError(
            "discovery remains ambiguous; planner must perform bounded "
            "follow-up discovery or ask a human"
        )

    plan = decode_plan(
        cast(dict[str, Any], raw_plan),
        state=state,
        discovery=discovery,
        available_capabilities=available_capabilities,
        initial_evidence_ids=initial_evidence_ids,
        follow_up_evidence=follow_up_evidence,
        metadata_manifest=metadata_manifest,
    )
    validate_plan_semantics(
        plan,
        capability_effects,
        allow_required_source_static=False,
    )
    form_intent = validate_form_plan(plan)
    plan = _canonicalize_form_acceptance_plan(plan, form_intent)
    _validate_model_acceptance_contract(
        plan,
        state=state,
        discovery=discovery,
        initial_evidence_ids=initial_evidence_ids,
        follow_up_evidence=follow_up_evidence,
        follow_up_content=follow_up_content,
        form_intent=form_intent,
    )
    _validate_executor_compatibility(plan)

    if ambiguous:
        _validate_ambiguity_resolution(plan, discovery, follow_up_evidence)
    return decision, reason, plan


def _canonicalize_corrected_form_plan_payload(
    raw_plan: dict[str, Any],
    form_context: Mapping[str, str] | None,
) -> dict[str, Any]:
    if form_context is None:
        return raw_plan
    semantic_reference = form_context.get("semantic_reference")
    if not semantic_reference:
        return raw_plan
    resources = raw_plan.get("resources")
    if not isinstance(resources, list):
        return raw_plan
    matching = [
        item
        for item in resources
        if isinstance(item, dict)
        and item.get("mutating") is True
        and item.get("kind") == PlannedResourceKind.CONFIGURATION_TARGET.value
        and item.get("reference") == semantic_reference
    ]
    if len(matching) != 1:
        return raw_plan
    metadata_requests = raw_plan.get("metadata_requests", [])
    if metadata_requests not in ([], None):
        return raw_plan
    if (
        raw_plan.get("change_class") == PlanChangeClass.FORM.value
        and raw_plan.get("expected_mutation") == "configuration-change"
    ):
        return raw_plan
    canonical = dict(raw_plan)
    canonical["change_class"] = PlanChangeClass.FORM.value
    canonical["expected_mutation"] = "configuration-change"
    return canonical


def _canonicalize_form_acceptance_scenario(
    form_intent: FormPlanIntent,
    scenario: AcceptanceScenario,
) -> AcceptanceScenario:
    expected_object = form_intent.request.target.reference
    accepted_aliases = frozenset((form_intent.evidence_reference, form_intent.reference))
    steps = tuple(
        replace(step, target=expected_object)
        if step.kind is AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM
        and step.target in accepted_aliases
        else step
        for step in scenario.steps
    )
    if steps == scenario.steps:
        return scenario
    return replace(scenario, steps=steps)


def _canonicalize_form_acceptance_plan(
    plan: Plan,
    form_intent: FormPlanIntent | None,
) -> Plan:
    if form_intent is None:
        return plan
    changed = False
    verifications = []
    for verification in plan.verification_steps:
        if not isinstance(verification, PlannedEnterpriseVerification):
            verifications.append(verification)
            continue
        scenario = verification.acceptance
        assert scenario is not None
        canonical = _canonicalize_form_acceptance_scenario(form_intent, scenario)
        if canonical is not scenario:
            verification = replace(verification, acceptance=canonical)
            changed = True
        verifications.append(verification)
    if not changed:
        return plan
    return replace(plan, verification_steps=tuple(verifications))


def _validate_model_acceptance_contract(
    plan: Plan,
    *,
    state: TaskState,
    discovery: DiscoveryBundle,
    initial_evidence_ids: frozenset[str] | None,
    follow_up_evidence: EvidenceRefs,
    follow_up_content: Mapping[str, str] | None = None,
    form_intent: FormPlanIntent | None = None,
) -> None:
    content = {} if follow_up_content is None else follow_up_content
    enterprise_verifications = tuple(
        verification
        for verification in plan.verification_steps
        if verification.kind is VerificationKind.ENTERPRISE
    )
    if len(enterprise_verifications) > 1:
        raise PlannerValidationError(
            "model-planned Enterprise acceptance must consolidate all Enterprise criteria "
            "into one structured verification scenario"
        )
    target_material = _acceptance_grounding_material(
        plan,
        state=state,
        discovery=discovery,
        initial_evidence_ids=initial_evidence_ids,
        follow_up_evidence=follow_up_evidence,
        follow_up_content=content,
    )
    mutation_bound_evidence = frozenset(
        evidence_id
        for resource in plan.resources
        if resource.mutating
        for evidence_id in resource.evidence_ids
    )
    mutating_source_paths = frozenset(
        resource.reference
        for resource in plan.resources
        if resource.mutating and resource.kind is PlannedResourceKind.SOURCE_PATH
    )
    mutating_targets = frozenset(
        resource.reference
        for resource in plan.resources
        if resource.mutating and resource.kind is PlannedResourceKind.CONFIGURATION_TARGET
    )
    expected_material = _acceptance_grounding_material(
        plan,
        state=state,
        discovery=discovery,
        initial_evidence_ids=initial_evidence_ids,
        follow_up_evidence=follow_up_evidence,
        follow_up_content=content,
        excluded_evidence_ids=mutation_bound_evidence,
        excluded_source_paths=mutating_source_paths,
        excluded_targets=mutating_targets,
    )
    resolved_object_targets = _acceptance_resolved_object_targets(
        plan,
        discovery=discovery,
        initial_evidence_ids=initial_evidence_ids,
        follow_up_evidence=follow_up_evidence,
    )
    for verification in enterprise_verifications:
        if not isinstance(verification, PlannedEnterpriseVerification):
            raise PlannerValidationError(
                "model-planned Enterprise verification requires structured acceptance"
            )
        scenario = verification.acceptance
        assert scenario is not None
        _validate_independent_business_state_requirement(
            plan,
            state=state,
            verification=verification,
        )
        _validate_form_acceptance_binding(form_intent, scenario)
        for step in scenario.steps:
            if (
                step.kind is AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM
                and step.target not in resolved_object_targets
            ):
                raise PlannerValidationError(
                    f"acceptance object target {step.target!r} is not resolved by cited "
                    "repository discovery/metadata evidence"
                )
            if step.target is not None and not _grounded_in(step.target, target_material):
                raise PlannerValidationError(
                    f"acceptance target {step.target!r} is not grounded in the user goal "
                    "or cited visible evidence"
                )
            if step.expected is not None and not _grounded_in(step.expected, expected_material):
                raise PlannerValidationError(
                    f"acceptance expected value {step.expected!r} is not grounded in the user goal "
                    "or independent cited visible evidence"
                )


def _validate_independent_business_state_requirement(
    plan: Plan,
    *,
    state: TaskState,
    verification: PlannedEnterpriseVerification,
) -> None:
    criteria = {item.criterion_id: item for item in plan.acceptance_criteria if item.required}
    texts = [state.goal]
    texts.extend(
        criteria[criterion_id].requirement
        for criterion_id in verification.criterion_ids
        if criterion_id in criteria
    )
    if any(_requires_independent_business_state_proof(text) for text in texts):
        raise PlannerValidationError(
            "persisted business-state acceptance requires an independent authoritative "
            "state assertion that the current browser contract does not provide"
        )


def _requires_independent_business_state_proof(value: str) -> bool:
    normalized = _normalized_grounding_text(value)
    return any(marker in normalized for marker in _PERSISTED_STATE_MARKERS) or any(
        pattern.search(normalized) is not None for pattern in _PERSISTED_STATE_PATTERNS
    )


_FORM_FIELD_ASSERTION_KINDS = frozenset(
    {
        AcceptanceStepKind.ASSERT_FIELD_USABLE,
        AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
    }
)


def _validate_form_acceptance_binding(
    form_intent: FormPlanIntent | None,
    scenario: AcceptanceScenario,
) -> None:
    if form_intent is None:
        if any(step.kind is AcceptanceStepKind.SET_FIELD_VALUE for step in scenario.steps):
            raise PlannerValidationError(
                "model-planned field input currently requires validated managed-form intent"
            )
        return
    expected_object = form_intent.request.target.reference
    open_steps = tuple(
        step for step in scenario.steps if step.kind is AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM
    )
    if not open_steps:
        raise PlannerValidationError(
            "managed-form acceptance must open the validated target object form"
        )
    if any(step.target != expected_object for step in open_steps):
        raise PlannerValidationError(
            "managed-form acceptance object target must match the validated form intent"
        )
    in_expected_form = False
    for step in scenario.steps:
        if step.kind is AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM:
            in_expected_form = step.target == expected_object
            continue
        if step.kind in {
            AcceptanceStepKind.NAVIGATE_SECTION,
            AcceptanceStepKind.NAVIGATE_LINK,
        }:
            in_expected_form = False
            continue
        if (
            step.kind
            in {
                AcceptanceStepKind.SET_FIELD_VALUE,
                AcceptanceStepKind.ASSERT_FIELD_USABLE,
                AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
            }
            and not in_expected_form
        ):
            raise PlannerValidationError(
                "managed-form field interaction requires the current validated target form context"
            )
    expected_control = form_intent.request.control_name
    if any(
        step.kind is AcceptanceStepKind.SET_FIELD_VALUE and step.target != expected_control
        for step in scenario.steps
    ):
        raise PlannerValidationError(
            "managed-form field input target must match the validated changed control identity"
        )
    if not any(
        step.kind in _FORM_FIELD_ASSERTION_KINDS and step.target == expected_control
        for step in scenario.steps
    ):
        raise PlannerValidationError(
            "managed-form acceptance must assert the validated changed control identity"
        )


def _acceptance_resolved_object_targets(
    plan: Plan,
    *,
    discovery: DiscoveryBundle,
    initial_evidence_ids: frozenset[str] | None,
    follow_up_evidence: EvidenceRefs,
) -> frozenset[str]:
    cited = set(plan.provenance_ids)
    cited.update(
        evidence_id for resource in plan.resources for evidence_id in resource.evidence_ids
    )
    visible = (
        frozenset(item.snippet_id for item in discovery.snippets)
        if initial_evidence_ids is None
        else initial_evidence_ids
    )
    references: set[str] = set()
    for snippet in discovery.snippets:
        if snippet.snippet_id not in cited or snippet.snippet_id not in visible:
            continue
        target = snippet.target
        if target is None and snippet.source_path is not None:
            _, target = resolve_source_resource(snippet.source_path)
        if target is not None:
            root = _configuration_root_reference(target.reference)
            if root is not None:
                references.add(root)
    for evidence_id in cited.intersection(follow_up_evidence):
        for reference in follow_up_evidence[evidence_id]:
            root = _configuration_root_reference(reference)
            if root is not None:
                references.add(root)
            try:
                source = SourcePath(reference)
            except (TypeError, ValueError):
                continue
            _, target = resolve_source_resource(source)
            if target is not None:
                references.add(ConfigurationTarget(target.object_type, target.name).reference)
    return frozenset(references)


def _configuration_root_reference(value: str) -> str | None:
    parts = value.split(".")
    if len(parts) < 2 or parts[0] not in _BROWSER_OBJECT_TYPES:
        return None
    try:
        return ConfigurationTarget(parts[0], parts[1]).reference
    except ValueError:
        return None


def _acceptance_grounding_material(
    plan: Plan,
    *,
    state: TaskState,
    discovery: DiscoveryBundle,
    initial_evidence_ids: frozenset[str] | None,
    follow_up_evidence: EvidenceRefs,
    follow_up_content: Mapping[str, str] | None = None,
    excluded_evidence_ids: frozenset[str] = frozenset(),
    excluded_source_paths: frozenset[str] = frozenset(),
    excluded_targets: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    content = {} if follow_up_content is None else follow_up_content
    cited = set(plan.provenance_ids)
    cited.update(
        evidence_id for resource in plan.resources for evidence_id in resource.evidence_ids
    )
    cited.difference_update(excluded_evidence_ids)
    visible = (
        frozenset(item.snippet_id for item in discovery.snippets)
        if initial_evidence_ids is None
        else initial_evidence_ids
    )
    material = [_normalized_grounding_text(state.goal)]
    for snippet in discovery.snippets:
        if snippet.snippet_id not in cited or snippet.snippet_id not in visible:
            continue
        if snippet.source_path is not None:
            if snippet.source_path.value in excluded_source_paths:
                continue
            if _source_path_overlaps_targets(snippet.source_path, excluded_targets):
                continue
        if snippet.target is not None and any(
            _metadata_references_overlap(snippet.target.reference, reference)
            for reference in excluded_targets
        ):
            continue
        material.append(_normalized_grounding_text(snippet.text))
        material.append(_normalized_grounding_text(snippet.reason))
        if snippet.source_path is not None:
            material.append(_normalized_grounding_text(snippet.source_path.value))
        if snippet.target is not None:
            material.append(_normalized_grounding_text(snippet.target.reference))
    for evidence_id in cited.intersection(follow_up_evidence):
        references = follow_up_evidence[evidence_id]
        if _follow_up_overlaps_mutation(
            references,
            excluded_source_paths=excluded_source_paths,
            excluded_targets=excluded_targets,
        ):
            continue
        material.extend(_normalized_grounding_text(reference) for reference in references)
        evidence_content = content.get(evidence_id)
        if evidence_content is not None:
            material.append(_normalized_grounding_text(evidence_content))
    return tuple(item for item in material if item)


def _follow_up_overlaps_mutation(
    references: frozenset[str],
    *,
    excluded_source_paths: frozenset[str],
    excluded_targets: frozenset[str],
) -> bool:
    for reference in references:
        if reference in excluded_source_paths:
            return True
        if any(_metadata_references_overlap(reference, target) for target in excluded_targets):
            return True
        try:
            path = SourcePath(reference)
        except (TypeError, ValueError):
            continue
        if _source_path_overlaps_targets(path, excluded_targets):
            return True
    return False


def _source_path_overlaps_targets(path: SourcePath, references: frozenset[str]) -> bool:
    _, target = resolve_source_resource(path)
    return target is not None and any(
        _metadata_references_overlap(target.reference, reference) for reference in references
    )


def _metadata_references_overlap(left: str, right: str) -> bool:
    return left == right or left.startswith(f"{right}.") or right.startswith(f"{left}.")


def _grounded_in(value: str, material: tuple[str, ...]) -> bool:
    needle = _normalized_grounding_text(value)
    if not needle:
        return _empty_expected_grounded(material)
    bounded = needle[0].isalnum() and needle[-1].isalnum()
    pattern = re.compile(rf"(?<!\w){re.escape(needle)}(?!\w)") if bounded else None
    return any(
        bool(pattern.search(item)) if pattern is not None else needle in item for item in material
    )


def _empty_expected_grounded(material: tuple[str, ...]) -> bool:
    for item in material:
        if _empty_expectation_negated(item):
            continue
        if '""' in item or "''" in item:
            return True
        if re.search(r"\b(?:empty|blank)\b", item):
            return True
        if re.search(r"\bclear(?:ed|ing)?\s+(?:the\s+)?(?:field|value)\b", item):
            return True
        if re.search(r"\bпуст\w*\b", item):
            return True
        if re.search(r"\bочист\w*\s+(?:поле|значение)\b", item):
            return True
    return False


def _empty_expectation_negated(value: str) -> bool:
    english = re.search(
        r"\b(?:not|never)\b[^.!?;\n]{0,48}(?:\b(?:empty|blank|clear(?:ed|ing)?)\b|\"\"|'')",
        value,
    )
    non_empty = re.search(r"\bnon[- ]?(?:empty|blank)\b", value)
    russian = re.search(
        r"\bне\b[^.!?;\n]{0,48}(?:\bпуст\w*\b|\bочист\w*\b|\"\"|'')",
        value,
    )
    return english is not None or non_empty is not None or russian is not None


def _normalized_grounding_text(value: str) -> str:
    return " ".join(value.casefold().split())


def _validate_executor_compatibility(plan: Plan) -> None:
    if plan.change_class is not PlanChangeClass.CODE_ONLY:
        return
    unsupported = sorted(
        {
            capability
            for step in plan.implementation_steps
            for capability in step.capabilities
            if capability not in _CODE_ONLY_EXECUTOR_IMPLEMENTATION_CAPABILITIES
        },
        key=lambda item: item.value,
    )
    if unsupported:
        raise PlannerValidationError(
            "code-only implementation steps may use only write_text and load_changes; "
            "unsupported: " + ", ".join(item.value for item in unsupported)
        )


def _validate_ambiguity_resolution(
    plan: Plan,
    discovery: DiscoveryBundle,
    follow_up_evidence: EvidenceRefs,
) -> None:
    used = {
        evidence_id
        for resource in plan.resources
        if resource.mutating
        for evidence_id in resource.evidence_ids
    }
    cited_follow_ups = used.intersection(follow_up_evidence)
    if not cited_follow_ups:
        raise PlannerAmbiguityError(
            "plan does not cite follow-up evidence that resolves the ambiguous target"
        )

    ambiguous_candidates = tuple(item for item in discovery.candidates if item.ambiguous)
    if len(ambiguous_candidates) < 2:
        return
    ambiguous_refs: set[str] = set()
    for candidate in ambiguous_candidates:
        ambiguous_refs.add(candidate.source_path.value)
        if candidate.target is not None:
            ambiguous_refs.add(candidate.target.reference)
    if not any(
        follow_up_evidence[evidence_id].intersection(ambiguous_refs)
        for evidence_id in cited_follow_ups
    ):
        raise PlannerAmbiguityError(
            "cited follow-up evidence is unrelated to the competing ambiguous candidates"
        )


def _has_unresolved_ambiguity(discovery: DiscoveryBundle) -> bool:
    if any(item.ambiguous for item in discovery.candidates):
        return True
    return any(
        any(marker in question.casefold() for marker in _AMBIGUITY_MARKERS)
        for question in discovery.unresolved_questions
    )
