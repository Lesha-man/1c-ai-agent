from __future__ import annotations

import pytest

from integrations.enterprise.scenario import (
    AcceptanceScenario as IntegrationAcceptanceScenario,
)
from integrations.enterprise.scenario import (
    AcceptanceStep as IntegrationAcceptanceStep,
)
from tools.acceptance import (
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
