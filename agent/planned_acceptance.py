from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from tools.acceptance import (
    ACCEPTANCE_ASSERTION_KINDS,
    ACCEPTANCE_MUTATING_KINDS,
    AcceptanceEvidence,
    AcceptanceMutationMode,
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
)
from tools.model import JsonProperty, JsonSchema, JsonType
from tools.onec import CapabilityName, TestScenarioId

from ._planner_types import PlannerValidationError, VerificationStep
from .state import VerificationKind

_MAX_ACCEPTANCE_NAME_CHARS = 256
_MAX_ACCEPTANCE_TEXT_CHARS = 4096
_MAX_ACCEPTANCE_PRECONDITIONS = 16
_MAX_ACCEPTANCE_STEPS = 32

_MODEL_STEP_KINDS = (
    AcceptanceStepKind.WEB_CLIENT_READY,
    AcceptanceStepKind.ASSERT_SECTION_PRESENT,
    AcceptanceStepKind.NAVIGATE_SECTION,
    AcceptanceStepKind.NAVIGATE_LINK,
    AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM,
    AcceptanceStepKind.ASSERT_COMMAND_PRESENT,
    AcceptanceStepKind.OPEN_COMMAND,
    AcceptanceStepKind.SET_FIELD_VALUE,
    AcceptanceStepKind.ASSERT_FIELD_USABLE,
    AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
)
_MODEL_STEP_KIND_SET = frozenset(_MODEL_STEP_KINDS)

_ID = JsonSchema(JsonType.STRING, min_length=1, max_length=128)
_TEXT = JsonSchema(
    JsonType.STRING,
    min_length=1,
    max_length=_MAX_ACCEPTANCE_TEXT_CHARS,
)
_EXPECTED_TEXT = JsonSchema(JsonType.STRING, max_length=_MAX_ACCEPTANCE_TEXT_CHARS)
_STEP_SCHEMA = JsonSchema(
    JsonType.OBJECT,
    properties=(
        JsonProperty("step_id", _ID),
        JsonProperty(
            "kind",
            JsonSchema(
                JsonType.STRING,
                enum_values=tuple(item.value for item in _MODEL_STEP_KINDS),
                min_length=1,
                max_length=64,
            ),
        ),
        JsonProperty("target", _TEXT, required=False),
        JsonProperty("expected", _EXPECTED_TEXT, required=False),
    ),
    max_properties=4,
)
_ACCEPTANCE_SCHEMA = JsonSchema(
    JsonType.OBJECT,
    description=(
        "Required when verification kind is enterprise; omit for designer/database. "
        "Include explicit disposable TEST preconditions and ordered semantic steps."
    ),
    properties=(
        JsonProperty(
            "name",
            JsonSchema(
                JsonType.STRING,
                min_length=1,
                max_length=_MAX_ACCEPTANCE_NAME_CHARS,
            ),
        ),
        JsonProperty(
            "preconditions",
            JsonSchema(
                JsonType.ARRAY,
                items=JsonSchema(JsonType.STRING, min_length=1, max_length=1024),
                max_items=_MAX_ACCEPTANCE_PRECONDITIONS,
            ),
        ),
        JsonProperty(
            "steps",
            JsonSchema(
                JsonType.ARRAY,
                items=_STEP_SCHEMA,
                max_items=_MAX_ACCEPTANCE_STEPS,
            ),
        ),
        JsonProperty("screenshot_on_failure", JsonSchema(JsonType.BOOLEAN)),
    ),
    max_properties=4,
)


@dataclass(frozen=True, slots=True)
class PlannedEnterpriseVerification(VerificationStep):
    """Model-planned Enterprise verification bound to a validated semantic scenario."""

    acceptance: AcceptanceScenario | None = None

    def __post_init__(self) -> None:
        VerificationStep.__post_init__(self)
        if self.kind is not VerificationKind.ENTERPRISE:
            raise PlannerValidationError(
                "planned Enterprise acceptance requires enterprise verification kind"
            )
        if self.capability is not CapabilityName.RUN_TEST:
            raise PlannerValidationError(
                "planned Enterprise acceptance requires run_test semantic capability"
            )
        scenario = self.acceptance
        if not isinstance(scenario, AcceptanceScenario):
            raise PlannerValidationError(
                "planned Enterprise verification requires structured acceptance"
            )
        scenario_id = scenario.scenario_id.value
        if scenario_id != self.verification_id and not scenario_id.startswith(
            f"{self.verification_id}:r"
        ):
            raise PlannerValidationError(
                "planned acceptance scenario ID must be legacy verification_id or a bound identity"
            )
        if not scenario.preconditions:
            raise PlannerValidationError(
                "model-planned acceptance requires explicit disposable TEST preconditions"
            )
        if any(step.kind not in _MODEL_STEP_KIND_SET for step in scenario.steps):
            raise PlannerValidationError(
                "planned acceptance contains an unsupported semantic action/assertion kind"
            )
        if not any(step.kind in ACCEPTANCE_ASSERTION_KINDS for step in scenario.steps):
            raise PlannerValidationError(
                "model-planned acceptance requires at least one independent semantic assertion"
            )
        confirmed_commands: set[str] = set()
        command_panel_context = False
        object_form_context = False
        for step in scenario.steps:
            if step.kind is AcceptanceStepKind.NAVIGATE_SECTION:
                command_panel_context = True
                object_form_context = False
                confirmed_commands.clear()
                continue
            if step.kind is AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM:
                command_panel_context = False
                object_form_context = True
                confirmed_commands.clear()
                continue
            if step.kind is AcceptanceStepKind.NAVIGATE_LINK:
                command_panel_context = False
                object_form_context = False
                confirmed_commands.clear()
                continue
            if step.kind is AcceptanceStepKind.SET_FIELD_VALUE:
                if not object_form_context:
                    raise PlannerValidationError(
                        "model-planned set-field-value requires an earlier "
                        "open-object-create-form semantic context"
                    )
                continue
            if step.kind is AcceptanceStepKind.ASSERT_COMMAND_PRESENT:
                assert step.target is not None
                if command_panel_context:
                    confirmed_commands.add(step.target)
                continue
            if step.kind is AcceptanceStepKind.OPEN_COMMAND:
                assert step.target is not None
                if not command_panel_context:
                    raise PlannerValidationError(
                        "model-planned open-command requires an earlier "
                        "navigate-section command-panel context"
                    )
                if step.target not in confirmed_commands:
                    raise PlannerValidationError(
                        "model-planned open-command requires an earlier "
                        "assert-command-present for the same semantic target"
                    )
                command_panel_context = False
                object_form_context = False
                confirmed_commands.clear()


def planned_acceptance_schema() -> JsonSchema:
    return _ACCEPTANCE_SCHEMA


def decode_planned_enterprise_verification(
    item: dict[str, Any],
    *,
    plan_revision: int = 1,
) -> PlannedEnterpriseVerification:
    if VerificationKind(item["kind"]) is not VerificationKind.ENTERPRISE:
        raise PlannerValidationError(
            "structured acceptance is valid only for enterprise verification"
        )
    raw_capability = item.get("capability")
    capability = None if raw_capability is None else CapabilityName(raw_capability)
    scenario = decode_acceptance_scenario(
        item["verification_id"],
        item.get("acceptance"),
        plan_revision=plan_revision,
    )
    return PlannedEnterpriseVerification(
        verification_id=item["verification_id"],
        kind=VerificationKind.ENTERPRISE,
        summary=item["summary"],
        resource_ids=tuple(item["resource_ids"]),
        criterion_ids=tuple(item["criterion_ids"]),
        capability=capability,
        acceptance=scenario,
    )


def decode_acceptance_scenario(
    verification_id: str,
    value: object,
    *,
    plan_revision: int = 1,
) -> AcceptanceScenario:
    if isinstance(plan_revision, bool) or not isinstance(plan_revision, int) or plan_revision < 1:
        raise PlannerValidationError("acceptance plan_revision must be a positive integer")
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise PlannerValidationError(
            "model-planned Enterprise verification requires structured acceptance"
        )
    expected_keys = {"name", "preconditions", "steps", "screenshot_on_failure"}
    if set(value) != expected_keys:
        raise PlannerValidationError(
            "structured acceptance fields do not match the repository contract"
        )
    name = value.get("name")
    preconditions = value.get("preconditions")
    raw_steps = value.get("steps")
    screenshot = value.get("screenshot_on_failure")
    if not isinstance(name, str):
        raise PlannerValidationError("acceptance name must be a string")
    if not isinstance(preconditions, list) or any(
        not isinstance(item, str) for item in preconditions
    ):
        raise PlannerValidationError("acceptance preconditions must be an array of strings")
    if not isinstance(raw_steps, list):
        raise PlannerValidationError("acceptance steps must be an array")
    if not isinstance(screenshot, bool):
        raise PlannerValidationError("screenshot_on_failure must be a boolean")

    steps: list[AcceptanceStep] = []
    try:
        for raw in raw_steps:
            if not isinstance(raw, dict) or any(not isinstance(key, str) for key in raw):
                raise PlannerValidationError("acceptance step must be an object")
            allowed = {"step_id", "kind", "target", "expected"}
            required = {"step_id", "kind"}
            if not required.issubset(raw) or set(raw) - allowed:
                raise PlannerValidationError(
                    "acceptance step fields do not match the repository contract"
                )
            kind = AcceptanceStepKind(raw["kind"])
            if kind not in _MODEL_STEP_KIND_SET:
                raise PlannerValidationError(
                    f"model-planned acceptance step kind is unsupported: {kind.value}"
                )
            steps.append(
                AcceptanceStep(
                    raw["step_id"],
                    kind,
                    raw.get("target"),
                    raw.get("expected"),
                )
            )
        evidence: tuple[AcceptanceEvidence, ...] = (AcceptanceEvidence.STRUCTURED_STEPS,)
        if screenshot:
            evidence = (*evidence, AcceptanceEvidence.SCREENSHOT_ON_FAILURE)
        mutation_mode = (
            AcceptanceMutationMode.MAY_COMMIT
            if any(step.kind in ACCEPTANCE_MUTATING_KINDS for step in steps)
            else AcceptanceMutationMode.READ_ONLY
        )
        normalized_preconditions = tuple(item.strip() for item in preconditions)
        scenario_id = _bound_scenario_id(
            verification_id,
            plan_revision=plan_revision,
            name=name.strip(),
            preconditions=normalized_preconditions,
            steps=tuple(steps),
            screenshot_on_failure=screenshot,
            mutation_mode=mutation_mode,
        )
        return AcceptanceScenario(
            scenario_id=scenario_id,
            name=name,
            steps=tuple(steps),
            preconditions=tuple(preconditions),
            expected_evidence=evidence,
            mutation_mode=mutation_mode,
        )
    except PlannerValidationError:
        raise
    except (TypeError, ValueError) as exc:
        raise PlannerValidationError(f"invalid structured acceptance: {exc}") from exc


def _bound_scenario_id(
    verification_id: str,
    *,
    plan_revision: int,
    name: str,
    preconditions: tuple[str, ...],
    steps: tuple[AcceptanceStep, ...],
    screenshot_on_failure: bool,
    mutation_mode: AcceptanceMutationMode,
) -> TestScenarioId:
    payload = {
        "verification_id": verification_id,
        "plan_revision": plan_revision,
        "name": name,
        "preconditions": list(preconditions),
        "steps": [
            {
                "step_id": step.step_id,
                "kind": step.kind.value,
                "target": step.target,
                "expected": step.expected,
            }
            for step in steps
        ],
        "screenshot_on_failure": screenshot_on_failure,
        "mutation_mode": mutation_mode.value,
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()[:16]
    return TestScenarioId(f"{verification_id}:r{plan_revision}:{digest}")


def acceptance_to_dict(scenario: AcceptanceScenario) -> dict[str, object]:
    screenshot = AcceptanceEvidence.SCREENSHOT_ON_FAILURE in scenario.expected_evidence
    return {
        "name": scenario.name,
        "preconditions": list(scenario.preconditions),
        "steps": [
            {
                "step_id": step.step_id,
                "kind": step.kind.value,
                **({} if step.target is None else {"target": step.target}),
                **({} if step.expected is None else {"expected": step.expected}),
            }
            for step in scenario.steps
        ],
        "screenshot_on_failure": screenshot,
    }


__all__ = [
    "PlannedEnterpriseVerification",
    "acceptance_to_dict",
    "decode_acceptance_scenario",
    "decode_planned_enterprise_verification",
    "planned_acceptance_schema",
]
