from __future__ import annotations

import pytest

from agent.planner import ExpectedMutationClass, PlanChangeClass, PlannedResourceKind
from agent.state import VerificationKind
from tests.realistic.extension_module_task import (
    FORM_EXTENSION_AFTER,
    FORM_EXTENSION_BEFORE,
    FORM_EXTENSION_SOURCE,
    FORM_EXTENSION_TASK_ID,
    build_form_module_extension_plan,
    form_module_extension_task,
)

_NOW = "2026-09-08T00:00:00Z"


def test_form_module_realistic_task_is_one_bounded_extension_bsl_change() -> None:
    task = form_module_extension_task()
    state, plan = build_form_module_extension_plan(task, now=_NOW)

    assert task["task_id"] == FORM_EXTENSION_TASK_ID
    assert task["target_path"] == FORM_EXTENSION_SOURCE.value
    assert task["allowed_paths"] == [FORM_EXTENSION_SOURCE.value]
    assert task["change_mode"] == "extension-only"
    assert task["module_class"] == "form-module"
    assert task["mutation"] == {
        "before": FORM_EXTENSION_BEFORE,
        "after": FORM_EXTENSION_AFTER,
    }
    assert plan.task_id == FORM_EXTENSION_TASK_ID
    assert plan.change_class is PlanChangeClass.CODE_ONLY
    assert plan.expected_mutation is ExpectedMutationClass.SOURCE_EDIT
    assert len(plan.resources) == 1
    assert plan.resources[0].kind is PlannedResourceKind.SOURCE_PATH
    assert plan.resources[0].reference == FORM_EXTENSION_SOURCE.value
    assert plan.resources[0].mutating
    assert {step.kind for step in plan.verification_steps} == {
        VerificationKind.DESIGNER,
        VerificationKind.ENTERPRISE,
    }
    assert state.task_id == FORM_EXTENSION_TASK_ID


def test_form_module_realistic_plan_rejects_scope_widening() -> None:
    task = form_module_extension_task()
    task["allowed_paths"] = [FORM_EXTENSION_SOURCE.value, "Ext/ManagedApplicationModule.bsl"]

    with pytest.raises(ValueError, match="mutation scope"):
        build_form_module_extension_plan(task, now=_NOW)
