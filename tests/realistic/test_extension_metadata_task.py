from __future__ import annotations

import pytest

from agent.planner import ExpectedMutationClass, PlanChangeClass, PlannedResourceKind
from agent.state import VerificationKind
from tests.realistic.extension_metadata_task import (
    METADATA_EXTENSION_ATTRIBUTE,
    METADATA_EXTENSION_TARGET,
    METADATA_EXTENSION_TASK_ID,
    build_structural_metadata_extension_plan,
    structural_metadata_extension_task,
)
from tools.metadata import AddAttributeRequest, MetadataOperationName

_NOW = "2026-09-17T00:00:00Z"


def test_structural_metadata_realistic_task_is_one_bounded_extension_operation() -> None:
    task = structural_metadata_extension_task()
    state, plan = build_structural_metadata_extension_plan(task, now=_NOW)

    assert task["task_id"] == METADATA_EXTENSION_TASK_ID
    assert task["target_reference"] == METADATA_EXTENSION_TARGET.reference
    assert task["operation"] == MetadataOperationName.ADD_ATTRIBUTE.value
    assert task["attribute"] == {
        "name": METADATA_EXTENSION_ATTRIBUTE.name,
        "type": METADATA_EXTENSION_ATTRIBUTE.value_type.upstream_spec,
    }
    assert task["change_mode"] == "extension-only"
    assert task["browser_required"] is False
    assert plan.task_id == METADATA_EXTENSION_TASK_ID
    assert plan.change_class is PlanChangeClass.METADATA
    assert plan.expected_mutation is ExpectedMutationClass.CONFIGURATION_CHANGE
    assert len(plan.resources) == 1
    assert plan.resources[0].kind is PlannedResourceKind.CONFIGURATION_TARGET
    assert plan.resources[0].reference == METADATA_EXTENSION_TARGET.reference
    assert plan.resources[0].mutating
    assert len(plan.metadata_requests) == 1
    assert plan.metadata_requests[0].operation is MetadataOperationName.ADD_ATTRIBUTE
    request = plan.metadata_requests[0].request
    assert isinstance(request, AddAttributeRequest)
    assert request.target == METADATA_EXTENSION_TARGET
    assert request.attribute == METADATA_EXTENSION_ATTRIBUTE
    assert {step.kind for step in plan.verification_steps} == {
        VerificationKind.DESIGNER,
        VerificationKind.DATABASE,
    }
    assert state.task_id == METADATA_EXTENSION_TASK_ID


def test_structural_metadata_realistic_plan_rejects_operation_widening() -> None:
    task = structural_metadata_extension_task()
    task["operation"] = MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE.value

    with pytest.raises(ValueError, match="operation"):
        build_structural_metadata_extension_plan(task, now=_NOW)


def test_structural_metadata_realistic_plan_rejects_attribute_widening() -> None:
    task = structural_metadata_extension_task()
    task["attribute"] = {"name": "Other", "type": "String(40)"}

    with pytest.raises(ValueError, match="attribute scope"):
        build_structural_metadata_extension_plan(task, now=_NOW)


def test_structural_metadata_realistic_plan_rejects_unproven_browser_requirement() -> None:
    task = structural_metadata_extension_task()
    task["browser_required"] = True

    with pytest.raises(ValueError, match="policy metadata"):
        build_structural_metadata_extension_plan(task, now=_NOW)
