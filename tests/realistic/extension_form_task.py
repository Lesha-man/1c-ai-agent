from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agent.form_intent import semantic_form_reference
from tools.forms import AddBoundInputFieldRequest
from tools.onec import ConfigurationTarget

EXTENSION_FORM_TASK_ID = "realistic-extension-form-structural"
EXTENSION_FORM_SECONDS = 300.0
TARGET = ConfigurationTarget("Catalog", "GoldenItem")
ROOT_REQUEST = AddBoundInputFieldRequest(TARGET, "ItemForm", "GoldenCode", "Code")
GROUP_REQUEST = AddBoundInputFieldRequest(
    TARGET,
    "ItemForm",
    "OneCAIGroupedDescription",
    "Description",
    group_name="OneCAIGroup",
)


def extension_form_task() -> dict[str, Any]:
    return {
        "task_id": EXTENSION_FORM_TASK_ID,
        "family": "extension-form",
        "request": (
            "В task-owned расширении измените ItemForm справочника GoldenItem: "
            "добавьте поле GoldenCode, связанное с Code, и отдельную группу OneCAIGroup "
            "с полем OneCAIGroupedDescription, связанным с Description. Базовую "
            "конфигурацию не изменяйте. После загрузки расширения подтвердите в свежем "
            "disposable TEST web client, что оба поля видимы, доступны для ввода и "
            "возвращают введенные значения."
        ),
        "change_mode": "extension-only",
        "budget": {"max_attempts": 1, "max_seconds": EXTENSION_FORM_SECONDS},
        "operations": [
            {
                "kind": ROOT_REQUEST.edit_operation.value,
                "resource_reference": semantic_form_reference(ROOT_REQUEST),
                "form_name": ROOT_REQUEST.form_name,
                "control_name": ROOT_REQUEST.control_name,
                "attribute_name": ROOT_REQUEST.attribute_name,
            },
            {
                "kind": GROUP_REQUEST.edit_operation.value,
                "resource_reference": semantic_form_reference(GROUP_REQUEST),
                "form_name": GROUP_REQUEST.form_name,
                "group_name": GROUP_REQUEST.group_name,
                "control_name": GROUP_REQUEST.control_name,
                "attribute_name": GROUP_REQUEST.attribute_name,
            },
        ],
        "acceptance": {
            "browser_required": True,
            "root_value": "93",
            "group_value": "Grouped 93",
        },
    }


def validate_extension_form_task(task: Mapping[str, Any]) -> None:
    if task.get("task_id") != EXTENSION_FORM_TASK_ID:
        raise ValueError("extension-form realistic task identity is invalid")
    if task.get("family") != "extension-form" or task.get("change_mode") != "extension-only":
        raise ValueError("extension-form realistic policy metadata is invalid")
    budget = task.get("budget")
    if not isinstance(budget, Mapping):
        raise TypeError("extension-form realistic budget is invalid")
    if budget.get("max_attempts") != 1 or budget.get("max_seconds") != EXTENSION_FORM_SECONDS:
        raise ValueError("extension-form realistic budget contract is invalid")
    operations = task.get("operations")
    if not isinstance(operations, list) or len(operations) != 2:
        raise ValueError("extension-form realistic task requires two operations")
    expected = (
        (ROOT_REQUEST, None),
        (GROUP_REQUEST, GROUP_REQUEST.group_name),
    )
    for raw, (request, group_name) in zip(operations, expected, strict=True):
        if not isinstance(raw, Mapping):
            raise TypeError("extension-form realistic operation is invalid")
        if raw.get("kind") != request.edit_operation.value:
            raise ValueError("extension-form realistic operation kind is invalid")
        if raw.get("resource_reference") != semantic_form_reference(request):
            raise ValueError("extension-form realistic semantic resource is invalid")
        if raw.get("form_name") != request.form_name:
            raise ValueError("extension-form realistic form identity is invalid")
        if raw.get("control_name") != request.control_name:
            raise ValueError("extension-form realistic control identity is invalid")
        if raw.get("attribute_name") != request.attribute_name:
            raise ValueError("extension-form realistic binding identity is invalid")
        if raw.get("group_name") != group_name:
            raise ValueError("extension-form realistic group identity is invalid")
    acceptance = task.get("acceptance")
    if not isinstance(acceptance, Mapping) or acceptance.get("browser_required") is not True:
        raise ValueError("extension-form realistic browser acceptance is required")
