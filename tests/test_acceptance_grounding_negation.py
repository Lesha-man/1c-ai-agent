from __future__ import annotations

import pytest

from agent._planner_parse import _grounded_in
from agent.verifier import _partial_test_observation_mismatch
from tests.test_structured_acceptance_retry import _scenario
from tools.onec import TestObservation, TestScenarioId, TestStepObservation


@pytest.mark.parametrize(
    "material",
    [
        ("the field итог must not be blank",),
        ("do not clear the field итог",),
        ('the field итог must not equal ""',),
        ("поле итог не должно быть пустым",),
        ("поле итог не очищать",),
    ],
)
def test_empty_expected_value_is_not_grounded_by_negated_requirements(
    material: tuple[str, ...],
) -> None:
    assert not _grounded_in("", material)


@pytest.mark.parametrize(
    "material",
    [
        ("the field итог must be blank",),
        ("clear the field итог",),
        ('the field итог must equal ""',),
        ("поле итог должно быть пустым",),
        ("очистить поле итог",),
    ],
)
def test_empty_expected_value_remains_grounded_by_explicit_empty_requirements(
    material: tuple[str, ...],
) -> None:
    assert _grounded_in("", material)


def test_partial_observation_rejects_wrong_scenario_identity() -> None:
    scenario = _scenario()
    observation = TestObservation(
        TestScenarioId("forged-other-scenario"),
        False,
        "forged partial observation",
        steps=(TestStepObservation("ready", True, "web client ready"),),
    )

    mismatch = _partial_test_observation_mismatch(
        observation,
        scenario.scenario_id,
        scenario,
    )

    assert mismatch is not None
    assert "different scenario" in mismatch
