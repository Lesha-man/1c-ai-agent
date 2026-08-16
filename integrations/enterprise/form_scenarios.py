from __future__ import annotations

from tools.forms import parse_managed_form_test_scenario
from tools.onec import TestScenarioId

from .scenario import AcceptanceScenario, AcceptanceStep, AcceptanceStepKind


def resolve_managed_form_scenario(scenario: TestScenarioId) -> AcceptanceScenario | None:
    request = parse_managed_form_test_scenario(scenario)
    if request is None:
        return None
    return AcceptanceScenario(
        scenario_id=scenario,
        name="Managed default object form field is visible and usable",
        preconditions=(
            "semantic form edit loaded into the disposable TEST infobase",
            "requested form was source-attested as the explicit default object form",
        ),
        steps=(
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep(
                "object",
                AcceptanceStepKind.NAVIGATE_LINK,
                f"{request.target.object_type}.{request.target.name}",
            ),
            AcceptanceStep("create", AcceptanceStepKind.CLICK_ELEMENT, "Создать"),
            AcceptanceStep(
                "field",
                AcceptanceStepKind.ASSERT_FIELD_USABLE,
                request.control_name,
            ),
        ),
        timeout_seconds=120.0,
    )


__all__ = ["resolve_managed_form_scenario"]
