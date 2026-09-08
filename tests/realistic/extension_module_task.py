from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from agent._planner_state import apply_plan
from agent.planner import (
    ExpectedMutationClass,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlanStep,
    PlanStepKind,
    VerificationStep,
)
from agent.state import AcceptanceCriterion, TaskState, TaskStatus, VerificationKind
from tools.onec import CapabilityName, SourcePath

CATALOG_EXTENSION_TASK_ID = "realistic-extension-catalog-object"
CATALOG_EXTENSION_SOURCE = SourcePath("Catalogs/GoldenItem/Ext/ObjectModule.bsl")
CATALOG_EXTENSION_BEFORE = 'ВызватьИсключение "catalog-extension";'
CATALOG_EXTENSION_AFTER = 'ВызватьИсключение "ONEC_AI_CATALOG_E2E";'
CATALOG_EXTENSION_SECONDS = 300.0


def catalog_object_extension_task() -> dict[str, Any]:
    """Repository-owned realistic task for the generalized extension BSL path."""

    return {
        "task_id": CATALOG_EXTENSION_TASK_ID,
        "family": "extension-code",
        "request": (
            "Исправьте обработчик ПередЗаписью модуля объекта справочника GoldenItem только в "
            "task-owned расширении. Базовую конфигурацию не изменяйте. После изменения загрузите "
            "расширение в disposable TEST, выполните проверку конфигурации и UpdateDBCfg и "
            "подтвердите в 1С:Предприятии, что обработчик расширения реально срабатывает."
        ),
        "target_path": CATALOG_EXTENSION_SOURCE.value,
        "allowed_paths": [CATALOG_EXTENSION_SOURCE.value],
        "mutation": {
            "before": CATALOG_EXTENSION_BEFORE,
            "after": CATALOG_EXTENSION_AFTER,
        },
        "budget": {"max_attempts": 1, "max_seconds": CATALOG_EXTENSION_SECONDS},
        "change_mode": "extension-only",
        "module_class": "catalog-object",
    }


def build_catalog_object_extension_plan(
    task: Mapping[str, Any],
    *,
    now: str,
) -> tuple[TaskState, Plan]:
    if task.get("task_id") != CATALOG_EXTENSION_TASK_ID:
        raise ValueError("catalog extension realistic task identity is invalid")
    if task.get("target_path") != CATALOG_EXTENSION_SOURCE.value:
        raise ValueError("catalog extension realistic target is invalid")
    if task.get("allowed_paths") != [CATALOG_EXTENSION_SOURCE.value]:
        raise ValueError("catalog extension realistic mutation scope is invalid")
    if task.get("change_mode") != "extension-only" or task.get("module_class") != "catalog-object":
        raise ValueError("catalog extension realistic policy metadata is invalid")
    mutation = task.get("mutation")
    if not isinstance(mutation, Mapping):
        raise TypeError("catalog extension realistic mutation is invalid")
    if (
        mutation.get("before") != CATALOG_EXTENSION_BEFORE
        or mutation.get("after") != CATALOG_EXTENSION_AFTER
    ):
        raise ValueError("catalog extension realistic mutation contract is invalid")
    goal = cast(str, task["request"])

    designer = AcceptanceCriterion(
        "catalog-extension-designer",
        1,
        "The task-owned catalog extension loads and passes Designer validation.",
        VerificationKind.DESIGNER,
    )
    enterprise = AcceptanceCriterion(
        "catalog-extension-behavior",
        1,
        "The authored catalog ObjectModule interception is observed in 1C:Enterprise.",
        VerificationKind.ENTERPRISE,
    )
    plan = Plan(
        plan_id="plan-realistic-extension-catalog-object",
        revision=1,
        task_id=CATALOG_EXTENSION_TASK_ID,
        task_goal=goal,
        rationale=(
            "Use the repository-certified adopted Catalog ObjectModule binding and mutate only "
            "the task-owned extension source."
        ),
        change_class=PlanChangeClass.CODE_ONLY,
        expected_mutation=ExpectedMutationClass.SOURCE_EDIT,
        resources=(
            PlannedResource(
                "catalog-object-module",
                PlannedResourceKind.SOURCE_PATH,
                CATALOG_EXTENSION_SOURCE.value,
                True,
                "Exact generalized extension BSL resource selected by repository-owned fixture policy.",
                ("realistic-extension-fixture",),
            ),
        ),
        implementation_steps=(
            PlanStep(
                "write-extension",
                PlanStepKind.IMPLEMENTATION,
                "Write only the authorized task-extension ObjectModule source.",
                ("catalog-object-module",),
                (CapabilityName.WRITE_TEXT,),
                (),
                True,
            ),
            PlanStep(
                "load-extension",
                PlanStepKind.IMPLEMENTATION,
                "Load the changed task extension into the disposable TEST.",
                ("catalog-object-module",),
                (CapabilityName.LOAD_CHANGES,),
                ("write-extension",),
                True,
            ),
        ),
        required_capabilities=(
            CapabilityName.WRITE_TEXT,
            CapabilityName.LOAD_CHANGES,
            CapabilityName.CHECK_CONFIGURATION,
            CapabilityName.RUN_TEST,
        ),
        preconditions=(),
        risks=(),
        unknowns=(),
        verification_steps=(
            VerificationStep(
                "designer",
                VerificationKind.DESIGNER,
                "Check the effective configuration after loading the task extension.",
                ("catalog-object-module",),
                ("catalog-extension-designer",),
                CapabilityName.CHECK_CONFIGURATION,
            ),
            VerificationStep(
                "enterprise",
                VerificationKind.ENTERPRISE,
                "Trigger a real catalog write and require the authored extension behavior.",
                ("catalog-object-module",),
                ("catalog-extension-behavior",),
                CapabilityName.RUN_TEST,
            ),
        ),
        acceptance_criteria=(designer, enterprise),
        provenance_ids=("realistic-extension-fixture",),
    )
    state = TaskState.create(task_id=plan.task_id, goal=goal, created_at=now).transition(
        TaskStatus.PLANNING,
        updated_at=now,
    )
    return apply_plan(state, plan, now=now), plan


__all__ = [
    "CATALOG_EXTENSION_AFTER",
    "CATALOG_EXTENSION_BEFORE",
    "CATALOG_EXTENSION_SECONDS",
    "CATALOG_EXTENSION_SOURCE",
    "CATALOG_EXTENSION_TASK_ID",
    "build_catalog_object_extension_plan",
    "catalog_object_extension_task",
]
