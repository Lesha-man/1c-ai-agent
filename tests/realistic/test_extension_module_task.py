from __future__ import annotations

import pytest

from agent.planner import ExpectedMutationClass, PlanChangeClass, PlannedResourceKind
from agent.state import VerificationKind
from tests.realistic.extension_module_task import (
    CATALOG_EXTENSION_AFTER,
    CATALOG_EXTENSION_BEFORE,
    CATALOG_EXTENSION_SOURCE,
    CATALOG_EXTENSION_TASK_ID,
    build_catalog_object_extension_plan,
    catalog_object_extension_task,
)

_NOW = "2026-09-08T00:00:00Z"


def test_catalog_object_realistic_task_is_one_bounded_extension_bsl_change() -> None:
    task = catalog_object_extension_task()
    state, plan = build_catalog_object_extension_plan(task, now=_NOW)

    assert task["task_id"] == CATALOG_EXTENSION_TASK_ID
    assert task["target_path"] == CATALOG_EXTENSION_SOURCE.value
    assert task["allowed_paths"] == [CATALOG_EXTENSION_SOURCE.value]
    assert task["change_mode"] == "extension-only"
    assert task["module_class"] == "catalog-object"
    assert task["mutation"] == {
        "before": CATALOG_EXTENSION_BEFORE,
        "after": CATALOG_EXTENSION_AFTER,
    }
    assert plan.task_id == CATALOG_EXTENSION_TASK_ID
    assert plan.change_class is PlanChangeClass.CODE_ONLY
    assert plan.expected_mutation is ExpectedMutationClass.SOURCE_EDIT
    assert len(plan.resources) == 1
    assert plan.resources[0].kind is PlannedResourceKind.SOURCE_PATH
    assert plan.resources[0].reference == CATALOG_EXTENSION_SOURCE.value
    assert plan.resources[0].mutating
    assert {step.kind for step in plan.verification_steps} == {
        VerificationKind.DESIGNER,
        VerificationKind.ENTERPRISE,
    }
    assert state.task_id == CATALOG_EXTENSION_TASK_ID


def test_catalog_object_realistic_plan_rejects_scope_widening() -> None:
    task = catalog_object_extension_task()
    task["allowed_paths"] = [CATALOG_EXTENSION_SOURCE.value, "Ext/ManagedApplicationModule.bsl"]

    with pytest.raises(ValueError, match="mutation scope"):
        build_catalog_object_extension_plan(task, now=_NOW)
