from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent._final_review_documentation import MAX_REVIEW_FOLLOW_UP_CALLS
from agent._planner_types import PlannerBudget
from agent.planner import PlanChangeClass
from scripts.run_realistic_form_canary import (
    FORM_CANARY_MAX_INPUT_TOKENS,
    FORM_CANARY_MAX_MODEL_TURNS,
    FORM_CANARY_MAX_OUTPUT_TOKENS,
    _form_execution_passes,
    _instrument_form_edit,
)
from scripts.run_realistic_luna_canary import (
    CANARY_INPUT_ALLOWANCE_PER_CALL,
    CANARY_OUTPUT_ALLOWANCE_PER_CALL,
)
from tests.realistic import luna_form_task
from tests.realistic.luna_form_task import (
    FORM_CANARY_CONTROL,
    FORM_CANARY_SECONDS,
    FORM_CANARY_TASK_ID,
    build_form_plan,
    form_request_from_task,
)
from tools.onec import CapabilityName


def _task() -> dict[str, object]:
    reference = (
        f"Catalog.GoldenItem.Form.ObjectForm.InputField.{FORM_CANARY_CONTROL}.Attribute.Description"
    )
    return {
        "task_id": FORM_CANARY_TASK_ID,
        "family": "form",
        "request": "Add the exact managed-form field.",
        "target_path": "Catalogs/GoldenItem/Forms/ObjectForm/Ext/Form.xml",
        "allowed_paths": ["Catalogs/GoldenItem/Forms/ObjectForm/Ext/Form.xml"],
        "mutation": {"before": f"<Form>{FORM_CANARY_CONTROL}</Form>", "after": "<Form />"},
        "budget": {"max_attempts": 1, "max_seconds": FORM_CANARY_SECONDS},
        "form": {
            "object_type": "Catalog",
            "object_name": "GoldenItem",
            "form_name": "ObjectForm",
            "control_name": FORM_CANARY_CONTROL,
            "attribute_name": "Description",
            "resource_reference": reference,
        },
    }


def test_managed_form_candidate_scan_caches_parent_default_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Path, str, str]] = []

    def resolve_default(
        object_path: Path,
        *,
        object_type: str,
        object_name: str,
    ) -> str | None:
        calls.append((object_path, object_type, object_name))
        return "ObjectForm"

    monkeypatch.setattr(luna_form_task, "_explicit_default_form", resolve_default)
    source = SimpleNamespace(
        root=tmp_path,
        files=(
            SimpleNamespace(
                relative="Catalogs/GoldenItem/Forms/ObjectForm/Ext/Form.xml",
                size=128,
            ),
            SimpleNamespace(
                relative="Catalogs/GoldenItem/Forms/OtherForm/Ext/Form.xml",
                size=64,
            ),
        ),
    )

    scan = luna_form_task._candidate_requests(cast(Any, source))

    assert scan.form_files == 2
    assert scan.parent_objects == 1
    assert scan.explicit_defaults == 1
    assert len(scan.candidates) == 1
    assert scan.candidates[0][1] == "Catalogs/GoldenItem/Forms/ObjectForm/Ext/Form.xml"
    assert len(calls) == 1
    assert calls[0][1:] == ("Catalog", "GoldenItem")


def test_managed_form_canary_builds_semantic_non_write_text_plan() -> None:
    task = _task()
    request = form_request_from_task(task)
    state, plan = build_form_plan(task, now="2026-09-05T00:00:00+00:00")

    assert request.control_name == FORM_CANARY_CONTROL
    assert plan.change_class is PlanChangeClass.FORM
    assert state.plan_revisions[-1].plan_id == plan.plan_id
    assert all(
        CapabilityName.WRITE_TEXT not in step.capabilities for step in plan.implementation_steps
    )
    assert CapabilityName.UPDATE_DATABASE not in plan.required_capabilities
    assert any(step.capability is CapabilityName.RUN_TEST for step in plan.verification_steps)


def test_managed_form_canary_rejects_tampered_semantic_reference() -> None:
    task = _task()
    form = task["form"]
    assert isinstance(form, dict)
    form["resource_reference"] = "Catalog.GoldenItem.Form.OtherForm"

    with pytest.raises(ValueError, match="resource reference"):
        form_request_from_task(task)


def test_managed_form_paid_budget_covers_bounded_planning_and_final_review() -> None:
    required_turns = PlannerBudget().max_model_turns + MAX_REVIEW_FOLLOW_UP_CALLS + 1
    assert FORM_CANARY_MAX_MODEL_TURNS >= required_turns
    assert FORM_CANARY_MAX_INPUT_TOKENS >= (
        FORM_CANARY_MAX_MODEL_TURNS * CANARY_INPUT_ALLOWANCE_PER_CALL
    )
    assert FORM_CANARY_MAX_OUTPUT_TOKENS >= (
        FORM_CANARY_MAX_MODEL_TURNS * CANARY_OUTPUT_ALLOWANCE_PER_CALL
    )

    workflow = (
        Path(__file__).resolve().parents[2]
        / ".github"
        / "workflows"
        / "realistic-luna-canary.yml"
    ).read_text(encoding="utf-8")
    assert (
        f'$env:PAID_PROXY_MAX_MODEL_TURNS = "{FORM_CANARY_MAX_MODEL_TURNS}"' in workflow
    )
    assert (
        f'$env:PAID_PROXY_MAX_INPUT_TOKENS = "{FORM_CANARY_MAX_INPUT_TOKENS}"' in workflow
    )
    assert (
        f'$env:PAID_PROXY_MAX_OUTPUT_TOKENS = "{FORM_CANARY_MAX_OUTPUT_TOKENS}"' in workflow
    )


@pytest.mark.asyncio
async def test_managed_form_instrumentation_resolves_runtime_wrappers() -> None:
    class FormTools:
        async def add_bound_input_field(self, *_args: object, **_kwargs: object) -> Any:
            return SimpleNamespace(succeeded=True, receipt=object())

    form_tools = FormTools()
    executor = SimpleNamespace(_form_tools=form_tools)
    repair = SimpleNamespace(_form_executor=executor)
    wrapped = SimpleNamespace(_inner=SimpleNamespace(_inner=repair))
    session = SimpleNamespace(runner=SimpleNamespace(_orchestrator=wrapped))
    counters: dict[str, int] = {}

    _instrument_form_edit(session, counters)
    result = await form_tools.add_bound_input_field()

    assert result.succeeded is True
    assert counters == {"form_edit_calls": 1, "form_edit_confirmed": 1}


def test_managed_form_gate_requires_semantic_edit_and_real_lifecycle() -> None:
    record = SimpleNamespace(
        dump_operations=2,
        load_operations=1,
        designer_operations=1,
        database_update_operations=1,
        enterprise_operations=1,
        full_configuration_round_trips=0,
    )

    assert _form_execution_passes(
        record,
        form_edit_confirmed=1,
        write_text_calls=0,
        enterprise_outcomes=["succeeded"],
    )
    assert not _form_execution_passes(
        record,
        form_edit_confirmed=0,
        write_text_calls=0,
        enterprise_outcomes=["succeeded"],
    )
    assert not _form_execution_passes(
        record,
        form_edit_confirmed=1,
        write_text_calls=1,
        enterprise_outcomes=["succeeded"],
    )
