from __future__ import annotations

from copy import deepcopy

import pytest

from agent.form_intent import semantic_form_reference
from tests.realistic.extension_form_task import (
    EXTENSION_FORM_TASK_ID,
    GROUP_REQUEST,
    ROOT_REQUEST,
    extension_form_task,
    validate_extension_form_task,
)
from tools.forms import FormOperationName


def test_extension_form_realistic_task_binds_two_structural_operations_and_browser_acceptance() -> (
    None
):
    task = extension_form_task()

    validate_extension_form_task(task)

    assert task["task_id"] == EXTENSION_FORM_TASK_ID
    assert task["change_mode"] == "extension-only"
    operations = task["operations"]
    assert [item["kind"] for item in operations] == [
        FormOperationName.ADD_BOUND_INPUT_FIELD.value,
        FormOperationName.ADD_BOUND_INPUT_GROUP.value,
    ]
    assert operations[0]["resource_reference"] == semantic_form_reference(ROOT_REQUEST)
    assert operations[1]["resource_reference"] == semantic_form_reference(GROUP_REQUEST)
    assert task["acceptance"] == {
        "browser_required": True,
        "root_value": "93",
        "group_value": "Grouped 93",
    }


def test_extension_form_realistic_task_rejects_weakened_browser_contract() -> None:
    task = deepcopy(extension_form_task())
    task["acceptance"]["browser_required"] = False

    with pytest.raises(ValueError, match="browser acceptance"):
        validate_extension_form_task(task)
