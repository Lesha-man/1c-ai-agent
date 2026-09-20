from __future__ import annotations

from tools.metadata import MetadataOperationName, MetadataScalarKind
from tools.model import JsonProperty, JsonSchema, JsonType
from tools.onec import CapabilityName

from ._planner_types import (
    MAX_PLAN_CRITERIA,
    MAX_PLAN_LIST_ITEMS,
    MAX_PLAN_PROVENANCE_IDS,
    MAX_PLAN_RESOURCES,
    MAX_PLAN_STEPS,
    MAX_PLAN_TEXT_CHARS,
    MAX_PLAN_VERIFICATIONS,
    PLAN_SCHEMA_VERSION,
    ExpectedMutationClass,
    PlanChangeClass,
    PlannedResourceKind,
    PlanningDecision,
    PlanStepKind,
)
from .planned_acceptance import planned_acceptance_schema
from .state import VerificationKind

_DOCUMENTATION_DECISION = "documentation"
_DOCUMENTATION_OPERATIONS = ("search", "read")
_STANDARDS_DECISION = "standards"
_STANDARDS_OPERATIONS = ("search", "read")


def _enum_schema(values: tuple[str, ...], *, max_length: int = 64) -> JsonSchema:
    return JsonSchema(
        JsonType.STRING,
        enum_values=values,
        min_length=1,
        max_length=max_length,
    )


_ID = JsonSchema(
    JsonType.STRING,
    description="Must contain at least one non-whitespace character.",
    min_length=1,
    max_length=128,
)
_TEXT = JsonSchema(
    JsonType.STRING,
    description="Must contain at least one non-whitespace character.",
    min_length=1,
    max_length=MAX_PLAN_TEXT_CHARS,
)
_TASK_GOAL = JsonSchema(
    JsonType.STRING,
    description="Must contain at least one non-whitespace character.",
    min_length=1,
    max_length=8192,
)
_CAPABILITY = _enum_schema(
    tuple(item.value for item in CapabilityName),
    max_length=128,
)
_MODEL_VERIFICATION_KIND = _enum_schema(
    (
        VerificationKind.DESIGNER.value,
        VerificationKind.DATABASE.value,
        VerificationKind.ENTERPRISE.value,
    )
)
_PARSE_VERIFICATION_KIND = _enum_schema(
    tuple(item.value for item in VerificationKind if item is not VerificationKind.CUSTOM)
)
_STRING_LIST = JsonSchema(
    JsonType.ARRAY,
    items=_TEXT,
    max_items=MAX_PLAN_LIST_ITEMS,
)
_ID_LIST = JsonSchema(
    JsonType.ARRAY,
    items=_ID,
    max_items=MAX_PLAN_PROVENANCE_IDS,
)

_RESOURCE = JsonSchema(
    JsonType.OBJECT,
    properties=(
        JsonProperty("resource_id", _ID),
        JsonProperty(
            "kind",
            _enum_schema(tuple(item.value for item in PlannedResourceKind)),
        ),
        JsonProperty("reference", _TEXT),
        JsonProperty("mutating", JsonSchema(JsonType.BOOLEAN)),
        JsonProperty("justification", _TEXT),
        JsonProperty("evidence_ids", _ID_LIST),
        JsonProperty("discovery_step_id", _ID, required=False),
    ),
    max_properties=7,
)
_STEP = JsonSchema(
    JsonType.OBJECT,
    properties=(
        JsonProperty("step_id", _ID),
        JsonProperty(
            "kind",
            _enum_schema((PlanStepKind.IMPLEMENTATION.value,)),
        ),
        JsonProperty("summary", _TEXT),
        JsonProperty(
            "resource_ids",
            JsonSchema(
                JsonType.ARRAY,
                items=_ID,
                max_items=MAX_PLAN_RESOURCES,
            ),
        ),
        JsonProperty(
            "capabilities",
            JsonSchema(
                JsonType.ARRAY,
                items=_CAPABILITY,
                max_items=len(CapabilityName),
            ),
        ),
        JsonProperty(
            "depends_on",
            JsonSchema(
                JsonType.ARRAY,
                items=_ID,
                max_items=MAX_PLAN_STEPS,
            ),
        ),
        JsonProperty("mutates", JsonSchema(JsonType.BOOLEAN)),
    ),
    max_properties=7,
)
_METADATA_TARGET = JsonSchema(
    JsonType.OBJECT,
    properties=(
        JsonProperty("object_type", _ID),
        JsonProperty("name", _ID),
    ),
    max_properties=2,
)
_METADATA_TYPE = JsonSchema(
    JsonType.OBJECT,
    properties=(
        JsonProperty(
            "kind",
            _enum_schema(tuple(item.value for item in MetadataScalarKind)),
        ),
        JsonProperty(
            "string_length",
            JsonSchema(JsonType.INTEGER, minimum=1, maximum=1024),
            required=False,
        ),
        JsonProperty(
            "number_digits",
            JsonSchema(JsonType.INTEGER, minimum=1, maximum=31),
            required=False,
        ),
        JsonProperty(
            "number_fraction_digits",
            JsonSchema(JsonType.INTEGER, minimum=0, maximum=31),
            required=False,
        ),
    ),
    max_properties=4,
)
_METADATA_ATTRIBUTE = JsonSchema(
    JsonType.OBJECT,
    properties=(
        JsonProperty("name", _ID),
        JsonProperty("value_type", _METADATA_TYPE),
    ),
    max_properties=2,
)
_METADATA_REQUEST = JsonSchema(
    JsonType.OBJECT,
    properties=(
        JsonProperty(
            "operation",
            _enum_schema(tuple(item.value for item in MetadataOperationName)),
        ),
        JsonProperty("target", _METADATA_TARGET),
        JsonProperty("attribute", _METADATA_ATTRIBUTE),
        JsonProperty("tabular_section", _ID, required=False),
    ),
    max_properties=4,
)
_DOCUMENTATION_REQUEST = JsonSchema(
    JsonType.OBJECT,
    properties=(
        JsonProperty("operation", _enum_schema(_DOCUMENTATION_OPERATIONS)),
        JsonProperty(
            "query",
            JsonSchema(
                JsonType.STRING,
                description="Must contain at least one non-whitespace character.",
                min_length=1,
                max_length=512,
            ),
            required=False,
        ),
        JsonProperty(
            "locator",
            JsonSchema(
                JsonType.STRING,
                description="Must contain at least one non-whitespace character.",
                min_length=1,
                max_length=2048,
            ),
            required=False,
        ),
    ),
    max_properties=3,
)

_STANDARDS_REQUEST = JsonSchema(
    JsonType.OBJECT,
    properties=(
        JsonProperty("operation", _enum_schema(_STANDARDS_OPERATIONS)),
        JsonProperty(
            "query",
            JsonSchema(
                JsonType.STRING,
                description="Must contain at least one non-whitespace character.",
                min_length=1,
                max_length=512,
            ),
            required=False,
        ),
        JsonProperty(
            "evidence_id",
            JsonSchema(
                JsonType.STRING,
                description="Must identify previously accepted v8std evidence.",
                min_length=1,
                max_length=512,
            ),
            required=False,
        ),
    ),
    max_properties=3,
)


def _verification_schema(verification_kind: JsonSchema) -> JsonSchema:
    return JsonSchema(
        JsonType.OBJECT,
        properties=(
            JsonProperty("verification_id", _ID),
            JsonProperty("kind", verification_kind),
            JsonProperty("summary", _TEXT),
            JsonProperty(
                "resource_ids",
                JsonSchema(
                    JsonType.ARRAY,
                    items=_ID,
                    max_items=MAX_PLAN_RESOURCES,
                ),
            ),
            JsonProperty(
                "criterion_ids",
                JsonSchema(
                    JsonType.ARRAY,
                    items=_ID,
                    max_items=MAX_PLAN_CRITERIA,
                ),
            ),
            JsonProperty("capability", _CAPABILITY, required=False),
            JsonProperty("acceptance", planned_acceptance_schema(), required=False),
        ),
        max_properties=7,
    )


def _criterion_schema(verification_kind: JsonSchema) -> JsonSchema:
    return JsonSchema(
        JsonType.OBJECT,
        properties=(
            JsonProperty("criterion_id", _ID),
            JsonProperty("requirement", _TEXT),
            JsonProperty("verification_kind", verification_kind),
        ),
        max_properties=3,
    )


def _plan_schema(verification_kind: JsonSchema) -> JsonSchema:
    verification = _verification_schema(verification_kind)
    criterion = _criterion_schema(verification_kind)
    return JsonSchema(
        JsonType.OBJECT,
        properties=(
            JsonProperty(
                "schema_version",
                JsonSchema(
                    JsonType.INTEGER,
                    minimum=PLAN_SCHEMA_VERSION,
                    maximum=PLAN_SCHEMA_VERSION,
                ),
            ),
            JsonProperty("plan_id", _ID),
            JsonProperty(
                "revision",
                JsonSchema(
                    JsonType.INTEGER,
                    minimum=1,
                    maximum=10_000,
                ),
            ),
            JsonProperty("task_id", _ID),
            JsonProperty("task_goal", _TASK_GOAL),
            JsonProperty("rationale", _TEXT),
            JsonProperty(
                "change_class",
                _enum_schema(tuple(item.value for item in PlanChangeClass)),
            ),
            JsonProperty(
                "expected_mutation",
                _enum_schema(tuple(item.value for item in ExpectedMutationClass)),
            ),
            JsonProperty(
                "resources",
                JsonSchema(
                    JsonType.ARRAY,
                    items=_RESOURCE,
                    max_items=MAX_PLAN_RESOURCES,
                ),
            ),
            JsonProperty(
                "implementation_steps",
                JsonSchema(
                    JsonType.ARRAY,
                    items=_STEP,
                    max_items=MAX_PLAN_STEPS,
                ),
            ),
            JsonProperty(
                "required_capabilities",
                JsonSchema(
                    JsonType.ARRAY,
                    items=_CAPABILITY,
                    max_items=len(CapabilityName),
                ),
            ),
            JsonProperty("preconditions", _STRING_LIST),
            JsonProperty("risks", _STRING_LIST),
            JsonProperty("unknowns", _STRING_LIST),
            JsonProperty(
                "verification_steps",
                JsonSchema(
                    JsonType.ARRAY,
                    items=verification,
                    max_items=MAX_PLAN_VERIFICATIONS,
                ),
            ),
            JsonProperty(
                "acceptance_criteria",
                JsonSchema(
                    JsonType.ARRAY,
                    items=criterion,
                    max_items=MAX_PLAN_CRITERIA,
                ),
            ),
            JsonProperty(
                "provenance_ids",
                JsonSchema(
                    JsonType.ARRAY,
                    items=_ID,
                    max_items=MAX_PLAN_PROVENANCE_IDS,
                ),
            ),
            JsonProperty(
                "metadata_requests",
                JsonSchema(
                    JsonType.ARRAY,
                    items=_METADATA_REQUEST,
                    max_items=1,
                ),
                required=False,
            ),
            JsonProperty(
                "broad_change_justification",
                _TEXT,
                required=False,
            ),
        ),
        max_properties=19,
    )


def _output_schema(plan: JsonSchema) -> JsonSchema:
    return JsonSchema(
        JsonType.OBJECT,
        properties=(
            JsonProperty(
                "decision",
                _enum_schema(
                    (
                        PlanningDecision.PLAN.value,
                        PlanningDecision.NEEDS_HUMAN.value,
                        PlanningDecision.UNSUPPORTED.value,
                        _DOCUMENTATION_DECISION,
                        _STANDARDS_DECISION,
                    )
                ),
            ),
            JsonProperty("reason", _TEXT),
            JsonProperty("plan", plan, required=False),
            JsonProperty(
                "documentation_request",
                _DOCUMENTATION_REQUEST,
                required=False,
            ),
            JsonProperty(
                "standards_request",
                _STANDARDS_REQUEST,
                required=False,
            ),
        ),
        max_properties=5,
    )


PLANNER_OUTPUT_SCHEMA = _output_schema(_plan_schema(_MODEL_VERIFICATION_KIND))
PLANNER_PARSE_SCHEMA = _output_schema(_plan_schema(_PARSE_VERIFICATION_KIND))


def planner_output_schema() -> JsonSchema:
    return PLANNER_OUTPUT_SCHEMA


def planner_parse_schema() -> JsonSchema:
    return PLANNER_PARSE_SCHEMA
