from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from agent._planner_state import apply_plan
from agent.planner import (
    ExpectedMutationClass,
    MetadataPlanRequest,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlanStep,
    PlanStepKind,
    VerificationStep,
)
from agent.state import AcceptanceCriterion, TaskState, TaskStatus, VerificationKind
from tools.metadata import (
    AddAttributeRequest,
    MetadataAttributeDefinition,
    MetadataAttributeType,
    MetadataOperationName,
)
from tools.onec import CapabilityName, ConfigurationTarget

METADATA_EXTENSION_TASK_ID = "realistic-extension-metadata-attribute"
METADATA_EXTENSION_TARGET = ConfigurationTarget("Catalog", "GoldenItem")
METADATA_EXTENSION_ATTRIBUTE = MetadataAttributeDefinition(
    "BenchmarkExtensionField",
    MetadataAttributeType.string(40),
)
METADATA_EXTENSION_SECONDS = 300.0


def structural_metadata_extension_task() -> dict[str, Any]:
    """Bounded unpaid realistic task for the typed task-extension metadata path."""

    return {
        "task_id": METADATA_EXTENSION_TASK_ID,
        "family": "extension-metadata",
        "request": (
            "Добавьте через task-owned расширение строковый реквизит BenchmarkExtensionField "
            "длиной 40 к существующему справочнику GoldenItem. Базовую конфигурацию не изменяйте. "
            "Загрузите структурное изменение в disposable TEST, выполните CheckConfig/UpdateDBCfg "
            "и независимо подтвердите, что реквизит принадлежит расширению. Пользовательскую "
            "видимость поля не заявляйте."
        ),
        "target_reference": METADATA_EXTENSION_TARGET.reference,
        "operation": MetadataOperationName.ADD_ATTRIBUTE.value,
        "attribute": {
            "name": METADATA_EXTENSION_ATTRIBUTE.name,
            "type": METADATA_EXTENSION_ATTRIBUTE.value_type.upstream_spec,
        },
        "budget": {"max_attempts": 1, "max_seconds": METADATA_EXTENSION_SECONDS},
        "change_mode": "extension-only",
        "browser_required": False,
    }


def build_structural_metadata_extension_plan(
    task: Mapping[str, Any],
    *,
    now: str,
) -> tuple[TaskState, Plan]:
    if task.get("task_id") != METADATA_EXTENSION_TASK_ID:
        raise ValueError("structural extension realistic task identity is invalid")
    if task.get("target_reference") != METADATA_EXTENSION_TARGET.reference:
        raise ValueError("structural extension realistic target is invalid")
    if task.get("operation") != MetadataOperationName.ADD_ATTRIBUTE.value:
        raise ValueError("structural extension realistic operation is invalid")
    if task.get("change_mode") != "extension-only" or task.get("browser_required") is not False:
        raise ValueError("structural extension realistic policy metadata is invalid")
    attribute = task.get("attribute")
    if not isinstance(attribute, Mapping):
        raise TypeError("structural extension realistic attribute contract is invalid")
    if (
        attribute.get("name") != METADATA_EXTENSION_ATTRIBUTE.name
        or attribute.get("type") != METADATA_EXTENSION_ATTRIBUTE.value_type.upstream_spec
    ):
        raise ValueError("structural extension realistic attribute scope is invalid")
    budget = task.get("budget")
    if not isinstance(budget, Mapping):
        raise TypeError("structural extension realistic budget is invalid")
    if budget.get("max_attempts") != 1 or budget.get("max_seconds") != METADATA_EXTENSION_SECONDS:
        raise ValueError("structural extension realistic budget changed")

    goal = cast(str, task["request"])
    request = AddAttributeRequest(METADATA_EXTENSION_TARGET, METADATA_EXTENSION_ATTRIBUTE)
    designer = AcceptanceCriterion(
        "extension-metadata-designer",
        1,
        "The task-owned extension structural metadata passes Designer validation.",
        VerificationKind.DESIGNER,
    )
    database = AcceptanceCriterion(
        "extension-metadata-database",
        1,
        "The disposable TEST database contains the structural extension update.",
        VerificationKind.DATABASE,
    )
    plan = Plan(
        plan_id="plan-realistic-extension-metadata-attribute",
        revision=1,
        task_id=METADATA_EXTENSION_TASK_ID,
        task_goal=goal,
        rationale=(
            "Use the repository-owned typed metadata operation, validated adopted-object "
            "materialization and independent base/extension inspection without a browser claim."
        ),
        change_class=PlanChangeClass.METADATA,
        expected_mutation=ExpectedMutationClass.CONFIGURATION_CHANGE,
        resources=(
            PlannedResource(
                "metadata-target",
                PlannedResourceKind.CONFIGURATION_TARGET,
                METADATA_EXTENSION_TARGET.reference,
                True,
                "Exact logical base object selected for task-owned extension routing.",
                ("realistic-extension-metadata",),
            ),
        ),
        implementation_steps=(
            PlanStep(
                "materialize-and-author",
                PlanStepKind.IMPLEMENTATION,
                "Resolve/materialize the adopted target and run the digest-bound typed edit.",
                ("metadata-target",),
                (CapabilityName.DUMP_OBJECTS,),
                (),
                True,
            ),
            PlanStep(
                "load-extension",
                PlanStepKind.IMPLEMENTATION,
                "Load the structural change into the task-owned extension.",
                ("metadata-target",),
                (CapabilityName.LOAD_CHANGES,),
                ("materialize-and-author",),
                True,
            ),
        ),
        required_capabilities=(
            CapabilityName.DUMP_OBJECTS,
            CapabilityName.LOAD_CHANGES,
            CapabilityName.CHECK_CONFIGURATION,
            CapabilityName.UPDATE_DATABASE,
        ),
        preconditions=(
            "GoldenItem exists in the immutable base and the task-owned extension is isolated.",
        ),
        risks=("Structural extension metadata requires an authoritative UpdateDBCfg.",),
        unknowns=(),
        verification_steps=(
            VerificationStep(
                "designer",
                VerificationKind.DESIGNER,
                "Run extension-scoped CheckConfig after the typed structural edit.",
                ("metadata-target",),
                (designer.criterion_id,),
                CapabilityName.CHECK_CONFIGURATION,
            ),
            VerificationStep(
                "database",
                VerificationKind.DATABASE,
                "Require current-attempt extension UpdateDBCfg evidence.",
                ("metadata-target",),
                (database.criterion_id,),
                CapabilityName.UPDATE_DATABASE,
            ),
        ),
        acceptance_criteria=(designer, database),
        provenance_ids=("realistic-extension-metadata",),
        metadata_requests=(
            MetadataPlanRequest(MetadataOperationName.ADD_ATTRIBUTE, request),
        ),
    )
    state = TaskState.create(task_id=plan.task_id, goal=goal, created_at=now).transition(
        TaskStatus.PLANNING,
        updated_at=now,
    )
    return apply_plan(state, plan, now=now), plan


__all__ = [
    "METADATA_EXTENSION_ATTRIBUTE",
    "METADATA_EXTENSION_SECONDS",
    "METADATA_EXTENSION_TARGET",
    "METADATA_EXTENSION_TASK_ID",
    "build_structural_metadata_extension_plan",
    "structural_metadata_extension_task",
]
