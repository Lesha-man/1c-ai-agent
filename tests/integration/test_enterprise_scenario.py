from __future__ import annotations

import pytest

from integrations.enterprise import (
    ACCEPTANCE_SCENARIO_SCHEMA_VERSION,
    AcceptanceCapability,
    AcceptanceEvidence,
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
)
from tools.onec import TestScenarioId as ScenarioId


def _scenario(
    *,
    name: str = "Fixture web client is ready",
    steps: tuple[AcceptanceStep, ...] | None = None,
    timeout_seconds: float = 120.0,
    preconditions: tuple[str, ...] = (),
    required_capabilities: tuple[AcceptanceCapability, ...] = (AcceptanceCapability.WEB_CLIENT,),
    expected_evidence: tuple[AcceptanceEvidence, ...] = (AcceptanceEvidence.STRUCTURED_STEPS,),
    schema_version: int = ACCEPTANCE_SCENARIO_SCHEMA_VERSION,
) -> AcceptanceScenario:
    return AcceptanceScenario(
        scenario_id=ScenarioId("fixture.web-ready"),
        name=name,
        steps=steps or (AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
        timeout_seconds=timeout_seconds,
        preconditions=preconditions,
        required_capabilities=required_capabilities,
        expected_evidence=expected_evidence,
        schema_version=schema_version,
    )


def test_scenario_is_versioned_bounded_and_semantic() -> None:
    scenario = _scenario(
        name="  Fixture ready  ",
        timeout_seconds=30,
        preconditions=("  disposable TEST infobase  ",),
    )

    assert scenario.schema_version == ACCEPTANCE_SCENARIO_SCHEMA_VERSION
    assert scenario.name == "Fixture ready"
    assert scenario.timeout_seconds == 30.0
    assert scenario.preconditions == ("disposable TEST infobase",)
    assert scenario.required_capabilities == (AcceptanceCapability.WEB_CLIENT,)
    assert scenario.expected_evidence == (AcceptanceEvidence.STRUCTURED_STEPS,)


def test_target_is_required_only_for_targeted_steps() -> None:
    with pytest.raises(ValueError, match="requires target"):
        AcceptanceStep("section", AcceptanceStepKind.ASSERT_SECTION_PRESENT)

    with pytest.raises(ValueError, match="does not accept target"):
        AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY, "Main")


def test_duplicate_step_ids_are_rejected() -> None:
    with pytest.raises(ValueError, match="step IDs must be unique"):
        _scenario(
            steps=(
                AcceptanceStep("same", AcceptanceStepKind.WEB_CLIENT_READY),
                AcceptanceStep("same", AcceptanceStepKind.ASSERT_SECTION_PRESENT, "Main"),
            )
        )


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), 601])
def test_timeout_is_bounded(timeout: float) -> None:
    with pytest.raises(ValueError, match="timeout_seconds"):
        _scenario(timeout_seconds=timeout)


def test_unknown_schema_version_is_rejected() -> None:
    with pytest.raises(ValueError, match="unsupported acceptance scenario schema version"):
        _scenario(schema_version=ACCEPTANCE_SCENARIO_SCHEMA_VERSION + 1)


def test_required_capabilities_and_structured_evidence_are_nonempty() -> None:
    with pytest.raises(ValueError, match="required_capabilities must be a non-empty tuple"):
        _scenario(required_capabilities=())

    with pytest.raises(ValueError, match="structured step evidence"):
        _scenario(expected_evidence=(AcceptanceEvidence.SCREENSHOT_ON_FAILURE,))


def test_contract_contains_no_upstream_command_names() -> None:
    serialized = " ".join(
        [
            *(kind.value for kind in AcceptanceStepKind),
            *(capability.value for capability in AcceptanceCapability),
            *(evidence.value for evidence in AcceptanceEvidence),
        ]
    )
    assert "cc-1c-skills" not in serialized
    assert "/web-test" not in serialized
