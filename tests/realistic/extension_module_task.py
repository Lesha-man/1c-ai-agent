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

FORM_EXTENSION_TASK_ID = "realistic-extension-form-module"
FORM_EXTENSION_SOURCE = SourcePath("Catalogs/GoldenItem/Forms/ItemForm/Ext/Form/Module.bsl")
FORM_EXTENSION_BEFORE = "Элементы.GoldenCode.Доступность = Ложь;"
FORM_EXTENSION_AFTER = "Элементы.GoldenCode.Доступность = Истина;"
FORM_EXTENSION_SECONDS = 300.0


def form_module_extension_task() -> dict[str, Any]:
    """Repository-owned realistic task for an already-adopted managed form module."""

    return {
        "task_id": FORM_EXTENSION_TASK_ID,
        "family": "extension-code",
        "request": (
            "Исправьте обработчик уже заимствованной формы ItemForm только в task-owned "
            "расширении: поле GoldenCode должно стать доступным при открытии формы. Не изменяйте "
            "Form.xml и базовую конфигурацию. После изменения загрузите расширение в disposable "
            "TEST, выполните CheckConfig/UpdateDBCfg и подтвердите поведение в 1С:Предприятии."
        ),
        "target_path": FORM_EXTENSION_SOURCE.value,
        "allowed_paths": [FORM_EXTENSION_SOURCE.value],
        "mutation": {
            "before": FORM_EXTENSION_BEFORE,
            "after": FORM_EXTENSION_AFTER,
        },
        "budget": {"max_attempts": 1, "max_seconds": FORM_EXTENSION_SECONDS},
        "change_mode": "extension-only",
        "module_class": "form-module",
    }


def build_form_module_extension_plan(
    task: Mapping[str, Any],
    *,
    now: str,
) -> tuple[TaskState, Plan]:
    if task.get("task_id") != FORM_EXTENSION_TASK_ID:
        raise ValueError("form extension realistic task identity is invalid")
    if task.get("target_path") != FORM_EXTENSION_SOURCE.value:
        raise ValueError("form extension realistic target is invalid")
    if task.get("allowed_paths") != [FORM_EXTENSION_SOURCE.value]:
        raise ValueError("form extension realistic mutation scope is invalid")
    if task.get("change_mode") != "extension-only" or task.get("module_class") != "form-module":
        raise ValueError("form extension realistic policy metadata is invalid")
    mutation = task.get("mutation")
    if not isinstance(mutation, Mapping):
        raise TypeError("form extension realistic mutation is invalid")
    if (
        mutation.get("before") != FORM_EXTENSION_BEFORE
        or mutation.get("after") != FORM_EXTENSION_AFTER
    ):
        raise ValueError("form extension realistic mutation contract is invalid")
    goal = cast(str, task["request"])

    designer = AcceptanceCriterion(
        "form-extension-designer",
        1,
        "The task-owned adopted form extension loads and passes Designer validation.",
        VerificationKind.DESIGNER,
    )
    enterprise = AcceptanceCriterion(
        "form-extension-behavior",
        1,
        "The authored FormModule changes the existing GoldenCode control behavior in Enterprise.",
        VerificationKind.ENTERPRISE,
    )
    plan = Plan(
        plan_id="plan-realistic-extension-form-module",
        revision=1,
        task_id=FORM_EXTENSION_TASK_ID,
        task_goal=goal,
        rationale=(
            "Use the repository-certified already-adopted managed FormModule binding and mutate "
            "only its task-owned extension BSL source."
        ),
        change_class=PlanChangeClass.CODE_ONLY,
        expected_mutation=ExpectedMutationClass.SOURCE_EDIT,
        resources=(
            PlannedResource(
                "form-module",
                PlannedResourceKind.SOURCE_PATH,
                FORM_EXTENSION_SOURCE.value,
                True,
                "Exact adopted-form BSL resource selected by repository-owned policy evidence.",
                ("realistic-extension-fixture",),
            ),
        ),
        implementation_steps=(
            PlanStep(
                "write-extension",
                PlanStepKind.IMPLEMENTATION,
                "Write only the authorized task-extension FormModule source.",
                ("form-module",),
                (CapabilityName.WRITE_TEXT,),
                (),
                True,
            ),
            PlanStep(
                "load-extension",
                PlanStepKind.IMPLEMENTATION,
                "Load the changed task extension into the disposable TEST.",
                ("form-module",),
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
        preconditions=(
            "ItemForm is already adopted into the task-owned extension with an existing OnOpen binding.",
        ),
        risks=(),
        unknowns=(),
        verification_steps=(
            VerificationStep(
                "designer",
                VerificationKind.DESIGNER,
                "Check the effective configuration after loading the task extension.",
                ("form-module",),
                ("form-extension-designer",),
                CapabilityName.CHECK_CONFIGURATION,
            ),
            VerificationStep(
                "enterprise",
                VerificationKind.ENTERPRISE,
                "Open the real managed form and require the authored field-availability behavior.",
                ("form-module",),
                ("form-extension-behavior",),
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
    "FORM_EXTENSION_AFTER",
    "FORM_EXTENSION_BEFORE",
    "FORM_EXTENSION_SECONDS",
    "FORM_EXTENSION_SOURCE",
    "FORM_EXTENSION_TASK_ID",
    "build_form_module_extension_plan",
    "form_module_extension_task",
]
