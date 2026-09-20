from __future__ import annotations

import pytest

from integrations.enterprise.scenario import (
    AcceptanceScenario as IntegrationAcceptanceScenario,
)
from integrations.enterprise.scenario import (
    AcceptanceStep as IntegrationAcceptanceStep,
)
from tools.acceptance import (
    ACCEPTANCE_ASSERTION_KINDS,
    ACCEPTANCE_MUTATING_KINDS,
    ACCEPTANCE_SCENARIO_SCHEMA_VERSION,
    AcceptanceMutationMode,
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
)
from tools.onec import TestScenarioId


def test_enterprise_scenario_module_reexports_provider_neutral_contract() -> None:
    assert IntegrationAcceptanceScenario is AcceptanceScenario
    assert IntegrationAcceptanceStep is AcceptanceStep


def test_provider_neutral_acceptance_contract_remains_bounded_and_read_only_by_default() -> None:
    scenario = AcceptanceScenario(
        scenario_id=TestScenarioId("task.acceptance"),
        name="Verify requested behavior",
        steps=(
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep("section", AcceptanceStepKind.ASSERT_SECTION_PRESENT, "Продажи"),
        ),
        preconditions=("disposable TEST contains the task fixture",),
    )

    assert scenario.schema_version == ACCEPTANCE_SCENARIO_SCHEMA_VERSION
    assert scenario.mutation_mode is AcceptanceMutationMode.READ_ONLY
    assert scenario.steps[1].target == "Продажи"
    assert AcceptanceStepKind.ASSERT_SECTION_PRESENT in ACCEPTANCE_ASSERTION_KINDS


def test_semantic_command_requires_explicit_may_commit_mode() -> None:
    command = AcceptanceStep("run", AcceptanceStepKind.OPEN_COMMAND, "Пересчитать")

    with pytest.raises(ValueError, match="require may-commit"):
        AcceptanceScenario(
            scenario_id=TestScenarioId("task.command.read-only"),
            name="Unsafe read-only command",
            steps=(command,),
        )
    with pytest.raises(ValueError, match="require may-commit"):
        AcceptanceScenario(
            scenario_id=TestScenarioId("task.create-form.read-only"),
            name="Unsafe read-only create form",
            steps=(
                AcceptanceStep(
                    "open",
                    AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM,
                    "Catalog.GoldenItem",
                ),
            ),
        )

    scenario = AcceptanceScenario(
        scenario_id=TestScenarioId("task.command"),
        name="Run bounded semantic command",
        steps=(command,),
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )

    assert scenario.mutation_mode is AcceptanceMutationMode.MAY_COMMIT
    assert AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM in ACCEPTANCE_MUTATING_KINDS
    assert AcceptanceStepKind.OPEN_COMMAND in ACCEPTANCE_MUTATING_KINDS
    assert AcceptanceStepKind.SET_FIELD_VALUE in ACCEPTANCE_MUTATING_KINDS

    conservative = AcceptanceScenario(
        scenario_id=TestScenarioId("task.conservative-mutation"),
        name="Repository-authored scenario may conservatively declare mutation",
        steps=(AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )
    assert conservative.mutation_mode is AcceptanceMutationMode.MAY_COMMIT


def test_field_value_assertion_requires_bounded_expected_value() -> None:
    step = AcceptanceStep(
        "value",
        AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
        "Наименование",
        "ООО Север",
    )

    assert step.target == "Наименование"
    assert step.expected == "ООО Север"
    assert AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS in ACCEPTANCE_ASSERTION_KINDS
    with pytest.raises(ValueError, match="requires expected"):
        AcceptanceStep("value", AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS, "Наименование")
    with pytest.raises(ValueError, match="does not accept expected"):
        AcceptanceStep("section", AcceptanceStepKind.ASSERT_SECTION_PRESENT, "Продажи", "extra")
    with pytest.raises(ValueError, match="outside its bound"):
        AcceptanceStep(
            "value",
            AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
            "Наименование",
            "x" * 4097,
        )


def test_provider_neutral_acceptance_contract_rejects_unbounded_or_ambiguous_steps() -> None:
    with pytest.raises(ValueError, match="requires target"):
        AcceptanceStep("section", AcceptanceStepKind.ASSERT_SECTION_PRESENT)
    with pytest.raises(ValueError, match="outside its bound"):
        AcceptanceStep("section", AcceptanceStepKind.ASSERT_SECTION_PRESENT, "x" * 4097)
    with pytest.raises(ValueError, match="step IDs must be unique"):
        AcceptanceScenario(
            scenario_id=TestScenarioId("task.duplicate"),
            name="Duplicate",
            steps=(
                AcceptanceStep("same", AcceptanceStepKind.WEB_CLIENT_READY),
                AcceptanceStep("same", AcceptanceStepKind.ASSERT_COMMAND_PRESENT, "Создать"),
            ),
        )
