from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from agent._planner_context import _SYSTEM_POLICY
from agent._planner_decode import _validate_provenance
from agent._planner_parse import (
    _canonicalize_corrected_form_plan_payload,
    _canonicalize_form_acceptance_scenario,
    _validate_form_acceptance_binding,
)
from agent._planner_types import (
    ExpectedMutationClass,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlannerBudget,
    PlannerValidationError,
    PlanStep,
    PlanStepKind,
)
from agent.discovery import (
    DISCOVERY_SCHEMA_VERSION,
    DiscoveryBundle,
    DiscoveryProvenance,
    DiscoverySnippet,
    DiscoverySourceKind,
)
from agent.form_intent import (
    parse_form_resource,
    semantic_form_reference,
    validate_form_plan,
)
from agent.planner import (
    _form_repair_has_initial_resource_evidence,
    _form_semantic_correction_context,
    _preserve_form_semantic_correction_context,
)
from tools.acceptance import (
    AcceptanceMutationMode,
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
)
from tools.forms import AddBoundInputFieldRequest
from tools.onec import CapabilityName, ConfigurationTarget, SourcePath, TestScenarioId


def _resource(
    reference: str,
    *,
    kind: PlannedResourceKind = PlannedResourceKind.CONFIGURATION_TARGET,
) -> PlannedResource:
    return PlannedResource(
        "form",
        kind,
        reference,
        True,
        "exact discovered managed form",
        ("form-evidence",),
    )


def _valid_reference() -> str:
    return semantic_form_reference(
        AddBoundInputFieldRequest(
            ConfigurationTarget("Catalog", "GoldenItem"),
            "ItemForm",
            "GoldenCode",
            "Code",
        )
    )


def _group_reference() -> str:
    return semantic_form_reference(
        AddBoundInputFieldRequest(
            ConfigurationTarget("Catalog", "GoldenItem"),
            "ItemForm",
            "GoldenGroupedCode",
            "Code",
            group_name="GoldenGroup",
        )
    )


def _plan(
    *,
    resource: PlannedResource | None = None,
    author_caps: tuple[CapabilityName, ...] = (CapabilityName.DUMP_OBJECTS,),
    required: tuple[CapabilityName, ...] | None = None,
) -> Any:
    target = resource or _resource(_valid_reference())
    author = PlanStep(
        "author",
        PlanStepKind.IMPLEMENTATION,
        "Analyze and semantically edit the discovered form.",
        (target.resource_id,),
        author_caps,
        (),
        True,
    )
    load = PlanStep(
        "load",
        PlanStepKind.IMPLEMENTATION,
        "Load the exact parent object scope containing the changed form.",
        (target.resource_id,),
        (CapabilityName.LOAD_CHANGES,),
        ("author",),
        True,
    )
    required_caps = required or tuple(dict.fromkeys((*author_caps, CapabilityName.LOAD_CHANGES)))
    return SimpleNamespace(
        change_class=PlanChangeClass.FORM,
        expected_mutation=ExpectedMutationClass.CONFIGURATION_CHANGE,
        resources=(target,),
        implementation_steps=(author, load),
        required_capabilities=required_caps,
    )


def _form_discovery() -> DiscoveryBundle:
    path = SourcePath("Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml")
    text = "managed form evidence"
    snippet = DiscoverySnippet(
        "form-evidence",
        DiscoverySourceKind.SOURCE,
        text,
        DiscoveryProvenance(
            "fixture",
            "revision-1",
            path.value,
            sha256="a" * 64,
            line_start=1,
            line_end=1,
        ),
        "exact managed form",
        path,
        ConfigurationTarget("Catalog", "GoldenItem", ("Form", "ItemForm")),
    )
    return DiscoveryBundle(
        DISCOVERY_SCHEMA_VERSION,
        "Add the requested field to the managed form.",
        ("GoldenItem",),
        (),
        (snippet,),
        (),
        (),
        (),
        len(text),
        8,
        False,
        (),
    )


def _form_correction_payload(*, evidence_id: str = "form-evidence") -> str:
    return json.dumps(
        {
            "decision": "plan",
            "reason": "Use the exact discovered form.",
            "plan": {
                "change_class": "form",
                "resources": [
                    {
                        "resource_id": "form",
                        "kind": "configuration-target",
                        "reference": _valid_reference(),
                        "mutating": True,
                        "evidence_ids": [evidence_id],
                    }
                ],
            },
        }
    )


def _browser_form_scenario(
    *,
    object_target: str = "Catalog.GoldenItem",
    field_target: str = "GoldenCode",
) -> AcceptanceScenario:
    return AcceptanceScenario(
        TestScenarioId("enterprise"),
        "Verify exact changed form control",
        (
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep(
                "open",
                AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM,
                object_target,
            ),
            AcceptanceStep(
                "field",
                AcceptanceStepKind.ASSERT_FIELD_USABLE,
                field_target,
            ),
        ),
        preconditions=("Disposable TEST contains the validated managed form.",),
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )


def test_form_browser_acceptance_canonicalizes_exact_form_aliases() -> None:
    intent = parse_form_resource(_resource(_valid_reference()))

    for alias in (intent.evidence_reference, intent.reference):
        canonical = _canonicalize_form_acceptance_scenario(
            intent,
            _browser_form_scenario(object_target=alias),
        )

        open_step = next(
            step
            for step in canonical.steps
            if step.kind is AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM
        )
        assert open_step.target == "Catalog.GoldenItem"
        _validate_form_acceptance_binding(intent, canonical)


def test_form_browser_acceptance_does_not_canonicalize_different_object() -> None:
    intent = parse_form_resource(_resource(_valid_reference()))
    scenario = _browser_form_scenario(object_target="Catalog.Other")

    canonical = _canonicalize_form_acceptance_scenario(intent, scenario)

    assert canonical is scenario
    with pytest.raises(PlannerValidationError, match="object target must match"):
        _validate_form_acceptance_binding(intent, canonical)


def test_form_browser_acceptance_binds_exact_object_and_control_identity() -> None:
    intent = parse_form_resource(_resource(_valid_reference()))

    _validate_form_acceptance_binding(intent, _browser_form_scenario())

    with pytest.raises(PlannerValidationError, match="object target must match"):
        _validate_form_acceptance_binding(
            intent,
            _browser_form_scenario(object_target="Catalog.Other"),
        )
    with pytest.raises(PlannerValidationError, match="changed control identity"):
        _validate_form_acceptance_binding(
            intent,
            _browser_form_scenario(field_target="OtherField"),
        )


def test_form_browser_acceptance_requires_explicit_semantic_form_open() -> None:
    intent = parse_form_resource(_resource(_valid_reference()))
    scenario = AcceptanceScenario(
        TestScenarioId("enterprise"),
        "Unsafe implicit current form",
        (
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep(
                "field",
                AcceptanceStepKind.ASSERT_FIELD_USABLE,
                "GoldenCode",
            ),
        ),
        preconditions=("Disposable TEST is available.",),
    )

    with pytest.raises(PlannerValidationError, match="must open the validated target object form"):
        _validate_form_acceptance_binding(intent, scenario)


def test_form_browser_field_input_binds_exact_validated_control() -> None:
    intent = parse_form_resource(_resource(_valid_reference()))
    valid = AcceptanceScenario(
        TestScenarioId("enterprise"),
        "Set exact changed control",
        (
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep(
                "open",
                AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM,
                "Catalog.GoldenItem",
            ),
            AcceptanceStep(
                "set",
                AcceptanceStepKind.SET_FIELD_VALUE,
                "GoldenCode",
                "93",
            ),
            AcceptanceStep(
                "field",
                AcceptanceStepKind.ASSERT_FIELD_USABLE,
                "GoldenCode",
            ),
        ),
        preconditions=("Disposable TEST contains the validated managed form.",),
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )

    _validate_form_acceptance_binding(intent, valid)

    wrong = AcceptanceScenario(
        TestScenarioId("enterprise-wrong"),
        "Reject wrong input target",
        (
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep(
                "open",
                AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM,
                "Catalog.GoldenItem",
            ),
            AcceptanceStep(
                "set",
                AcceptanceStepKind.SET_FIELD_VALUE,
                "OtherField",
                "93",
            ),
            AcceptanceStep(
                "field",
                AcceptanceStepKind.ASSERT_FIELD_USABLE,
                "GoldenCode",
            ),
        ),
        preconditions=("Disposable TEST contains the validated managed form.",),
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )
    with pytest.raises(PlannerValidationError, match="field input target must match"):
        _validate_form_acceptance_binding(intent, wrong)


def test_model_field_input_requires_managed_form_intent() -> None:
    scenario = AcceptanceScenario(
        TestScenarioId("enterprise-input"),
        "Reject unresolved field input",
        (
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep(
                "open",
                AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM,
                "Catalog.GoldenItem",
            ),
            AcceptanceStep(
                "set",
                AcceptanceStepKind.SET_FIELD_VALUE,
                "GoldenCode",
                "93",
            ),
            AcceptanceStep(
                "field",
                AcceptanceStepKind.ASSERT_FIELD_USABLE,
                "GoldenCode",
            ),
        ),
        preconditions=("Disposable TEST is available.",),
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )

    with pytest.raises(PlannerValidationError, match="requires validated managed-form intent"):
        _validate_form_acceptance_binding(None, scenario)


def test_managed_form_navigation_invalidates_field_interaction_context() -> None:
    intent = parse_form_resource(_resource(_valid_reference()))
    scenario = AcceptanceScenario(
        TestScenarioId("enterprise-stale-form"),
        "Reject field assertion after navigating away",
        (
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep(
                "open",
                AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM,
                "Catalog.GoldenItem",
            ),
            AcceptanceStep(
                "away",
                AcceptanceStepKind.NAVIGATE_SECTION,
                "Продажи",
            ),
            AcceptanceStep(
                "field",
                AcceptanceStepKind.ASSERT_FIELD_USABLE,
                "GoldenCode",
            ),
        ),
        preconditions=("Disposable TEST contains the validated managed form.",),
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )

    with pytest.raises(PlannerValidationError, match="current validated target form context"):
        _validate_form_acceptance_binding(intent, scenario)


def test_planner_policy_exposes_semantic_form_encoding_and_safety_rules() -> None:
    reference_syntax = "<type>.<object>.Form.<form>.InputField.<control>.Attribute.<attribute>"
    group_syntax = (
        "<type>.<object>.Form.<form>.Group.<group>.InputField.<control>.Attribute.<attribute>"
    )

    assert reference_syntax in _SYSTEM_POLICY
    assert group_syntax in _SYSTEM_POLICY
    assert "change_class=form" in _SYSTEM_POLICY
    assert "expected_mutation=configuration-change" in _SYSTEM_POLICY
    assert "never use generic write_text for Form.xml" in _SYSTEM_POLICY
    assert "never pre-authorize update_database" in _SYSTEM_POLICY


def test_planner_policy_keeps_form_semantic_correction_out_of_metadata_contract() -> None:
    assert (
        'Semantic-correction guidance for "metadata corrections" applies only to '
        "change_class=metadata, never to change_class=form."
    ) in _SYSTEM_POLICY
    assert (
        "For a form correction, required_capabilities must contain exactly dump_objects, "
        "load_changes, check_configuration, and run_test"
    ) in _SYSTEM_POLICY
    assert "update_database must not be included" in _SYSTEM_POLICY


def test_form_semantic_correction_requires_visible_initial_form_evidence() -> None:
    discovery = _form_discovery()
    budget = PlannerBudget()

    assert _form_repair_has_initial_resource_evidence(
        _form_correction_payload(),
        discovery,
        budget,
    )
    assert not _form_repair_has_initial_resource_evidence(
        _form_correction_payload(evidence_id="invented-evidence"),
        discovery,
        budget,
    )

    raw = json.loads(_form_correction_payload())
    raw["plan"]["resources"][0]["kind"] = "source-path"
    assert not _form_repair_has_initial_resource_evidence(
        json.dumps(raw),
        discovery,
        budget,
    )

    context = _form_semantic_correction_context(
        _form_correction_payload(),
        discovery,
        budget,
    )
    assert context == {
        "semantic_reference": _valid_reference(),
        "form_target": "Catalog.GoldenItem.Form.ItemForm",
        "object_target": "Catalog.GoldenItem",
        "control_target": "GoldenCode",
    }

    unrelated = _form_discovery()
    unrelated_snippet = unrelated.snippets[0]
    unrelated = replace(
        unrelated,
        snippets=(
            replace(
                unrelated_snippet,
                target=ConfigurationTarget("Catalog", "Other", ("Form", "ItemForm")),
            ),
        ),
    )
    assert (
        _form_semantic_correction_context(
            _form_correction_payload(),
            unrelated,
            budget,
        )
        is None
    )

    source_only = replace(
        discovery,
        snippets=(replace(discovery.snippets[0], target=None),),
    )
    assert (
        _form_semantic_correction_context(
            _form_correction_payload(),
            source_only,
            budget,
        )
        == context
    )


def test_corrected_form_payload_is_bound_to_validated_form_context() -> None:
    raw = json.loads(_form_correction_payload())["plan"]
    raw["change_class"] = "metadata"
    raw["expected_mutation"] = "unknown"
    context = {
        "semantic_reference": _valid_reference(),
        "form_target": "Catalog.GoldenItem.Form.ItemForm",
        "object_target": "Catalog.GoldenItem",
        "control_target": "GoldenCode",
    }

    corrected = _canonicalize_corrected_form_plan_payload(raw, context)

    assert corrected is not raw
    assert corrected["change_class"] == "form"
    assert corrected["expected_mutation"] == "configuration-change"
    assert corrected["resources"] == raw["resources"]


def test_corrected_form_payload_canonicalization_fails_closed_outside_exact_scope() -> None:
    raw = json.loads(_form_correction_payload())["plan"]
    raw["change_class"] = "metadata"
    raw["expected_mutation"] = "unknown"
    context = {
        "semantic_reference": _valid_reference(),
        "form_target": "Catalog.GoldenItem.Form.ItemForm",
        "object_target": "Catalog.GoldenItem",
        "control_target": "GoldenCode",
    }

    wrong_resource = json.loads(json.dumps(raw))
    wrong_resource["resources"][0]["reference"] = _group_reference()
    assert _canonicalize_corrected_form_plan_payload(wrong_resource, context) is wrong_resource

    metadata = json.loads(json.dumps(raw))
    metadata["metadata_requests"] = [{"operation": "add_attribute"}]
    assert _canonicalize_corrected_form_plan_payload(metadata, context) is metadata


def test_form_semantic_correction_context_survives_malformed_follow_up() -> None:
    current = {
        "semantic_reference": _valid_reference(),
        "form_target": "Catalog.GoldenItem.Form.ItemForm",
        "object_target": "Catalog.GoldenItem",
        "control_target": "GoldenCode",
    }

    assert _preserve_form_semantic_correction_context(current, None) == current

    replacement = {**current, "control_target": "OtherControl"}
    assert _preserve_form_semantic_correction_context(current, replacement) == replacement


def test_group_semantic_form_reference_round_trips_to_typed_request() -> None:
    intent = parse_form_resource(_resource(_group_reference()))

    assert intent.evidence_reference == "Catalog.GoldenItem.Form.ItemForm"
    assert intent.request.target == ConfigurationTarget("Catalog", "GoldenItem")
    assert intent.request.form_name == "ItemForm"
    assert intent.request.group_name == "GoldenGroup"
    assert intent.request.control_name == "GoldenGroupedCode"
    assert intent.request.attribute_name == "Code"
    assert intent.request.edit_operation.value == "add_bound_input_group"

    payload = json.loads(_form_correction_payload())
    payload["plan"]["resources"][0]["reference"] = _group_reference()
    assert _form_repair_has_initial_resource_evidence(
        json.dumps(payload),
        _form_discovery(),
        PlannerBudget(),
    )


def test_semantic_form_reference_round_trips_to_typed_request() -> None:
    resource = _resource(_valid_reference())

    intent = parse_form_resource(resource)

    assert intent.evidence_reference == "Catalog.GoldenItem.Form.ItemForm"
    assert intent.request.target == ConfigurationTarget("Catalog", "GoldenItem")
    assert intent.request.form_name == "ItemForm"
    assert intent.request.control_name == "GoldenCode"
    assert intent.request.attribute_name == "Code"
    assert intent.request.data_path == "Объект.Code"


def test_form_provenance_accepts_only_exact_discovered_parent_form() -> None:
    resource = _resource(_valid_reference())

    _validate_provenance(
        (resource,),
        ("form-evidence",),
        {"form-evidence": frozenset({"Catalog.GoldenItem.Form.ItemForm"})},
    )

    with pytest.raises(PlannerValidationError, match="not linked"):
        _validate_provenance(
            (resource,),
            ("form-evidence",),
            {"form-evidence": frozenset({"Catalog.GoldenItem.Form.OtherForm"})},
        )


def test_form_plan_requires_dump_then_partial_load_and_forbids_raw_write() -> None:
    intent = validate_form_plan(_plan())
    assert intent is not None and intent.request.control_name == "GoldenCode"

    with pytest.raises(PlannerValidationError, match="write_text"):
        validate_form_plan(
            _plan(
                author_caps=(CapabilityName.DUMP_OBJECTS, CapabilityName.WRITE_TEXT),
            )
        )


def test_form_plan_rejects_raw_form_source_resource_and_predetermined_update() -> None:
    raw = _resource(
        "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml",
        kind=PlannedResourceKind.SOURCE_PATH,
    )
    with pytest.raises(PlannerValidationError, match="configuration-target"):
        validate_form_plan(_plan(resource=raw))

    with pytest.raises(PlannerValidationError, match="UpdateDBCfg"):
        validate_form_plan(
            _plan(
                required=(
                    CapabilityName.DUMP_OBJECTS,
                    CapabilityName.LOAD_CHANGES,
                    CapabilityName.UPDATE_DATABASE,
                )
            )
        )
