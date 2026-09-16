from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from tools.metadata import (
    AddAttributeRequest,
    AddTabularSectionAttributeRequest,
    MetadataMutationRequest,
    MetadataOperationName,
)
from tools.model import ModelFailure
from tools.onec import CapabilityName

from .state import AcceptanceCriterion, TaskState, VerificationKind

PLAN_SCHEMA_VERSION = 1
MAX_PLAN_RESOURCES = 12
MAX_PLAN_STEPS = 12
MAX_PLAN_VERIFICATIONS = 12
MAX_PLAN_CRITERIA = 12
MAX_PLAN_LIST_ITEMS = 12
MAX_PLAN_TEXT_CHARS = 2048
MAX_PLAN_PROVENANCE_IDS = 32

_READ_ONLY_PLANNING_CAPABILITIES = frozenset(
    {
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
        CapabilityName.INSPECT_METADATA,
    }
)
_TAUTOLOGICAL_CRITERION_PHRASES = (
    "file changed",
    "file is changed",
    "write succeeded",
    "write returned success",
    "load succeeded",
    "load returned success",
    "tool succeeded",
    "файл изменен",
    "файл изменён",
    "запись успешна",
    "загрузка успешна",
)


class PlannerValidationError(ValueError):
    pass


class PlannerAmbiguityError(PlannerValidationError):
    pass


class PlannerUnsupportedError(PlannerValidationError):
    pass


class PlanningDecision(StrEnum):
    PLAN = "plan"
    NEEDS_HUMAN = "needs-human"
    UNSUPPORTED = "unsupported"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"


class PlanChangeClass(StrEnum):
    CODE_ONLY = "code-only"
    METADATA = "metadata"
    FORM = "form"
    MIXED = "mixed"
    UNKNOWN = "unknown"


class ExpectedMutationClass(StrEnum):
    SOURCE_EDIT = "source-edit"
    CONFIGURATION_CHANGE = "configuration-change"
    DATABASE_CHANGE = "database-change"
    UNKNOWN = "unknown"


class PlannedResourceKind(StrEnum):
    SOURCE_PATH = "source-path"
    CONFIGURATION_TARGET = "configuration-target"


class PlanStepKind(StrEnum):
    DISCOVERY = "discovery"
    IMPLEMENTATION = "implementation"


@dataclass(frozen=True, slots=True)
class PlannerBudget:
    max_model_turns: int = 3
    max_follow_up_calls: int = 8
    max_follow_up_evidence_chars: int = 8192
    max_initial_evidence_segments: int = 18

    def __post_init__(self) -> None:
        for name, value in (
            ("max_model_turns", self.max_model_turns),
            ("max_follow_up_calls", self.max_follow_up_calls),
            ("max_follow_up_evidence_chars", self.max_follow_up_evidence_chars),
            ("max_initial_evidence_segments", self.max_initial_evidence_segments),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class PlannedResource:
    resource_id: str
    kind: PlannedResourceKind
    reference: str
    mutating: bool
    justification: str
    evidence_ids: tuple[str, ...] = ()
    discovery_step_id: str | None = None

    def __post_init__(self) -> None:
        _require_id(self.resource_id, "resource_id")
        _require_text(self.reference, "resource reference")
        _require_text(self.justification, "resource justification")
        if not isinstance(self.kind, PlannedResourceKind):
            raise PlannerValidationError("resource kind must be a PlannedResourceKind")
        if not isinstance(self.mutating, bool):
            raise PlannerValidationError("resource mutating must be a boolean")
        _require_unique(self.evidence_ids, "resource evidence_ids")
        if len(self.evidence_ids) > MAX_PLAN_PROVENANCE_IDS:
            raise PlannerValidationError("resource evidence_ids exceed the plan bound")
        if self.discovery_step_id is not None:
            _require_id(self.discovery_step_id, "resource discovery_step_id")
        if self.mutating and not self.evidence_ids and self.discovery_step_id is None:
            raise PlannerValidationError(
                "mutating resource requires discovery evidence or a discovery step"
            )


@dataclass(frozen=True, slots=True)
class PlanStep:
    step_id: str
    kind: PlanStepKind
    summary: str
    resource_ids: tuple[str, ...]
    capabilities: tuple[CapabilityName, ...]
    depends_on: tuple[str, ...] = ()
    mutates: bool = False

    def __post_init__(self) -> None:
        _require_id(self.step_id, "step_id")
        _require_text(self.summary, "step summary")
        if not isinstance(self.kind, PlanStepKind):
            raise PlannerValidationError("step kind must be a PlanStepKind")
        _require_unique(self.resource_ids, "step resource_ids")
        _require_unique(
            tuple(item.value for item in self.capabilities),
            "step capabilities",
        )
        _require_unique(self.depends_on, "step depends_on")
        if not self.capabilities:
            raise PlannerValidationError("plan step requires at least one semantic capability")
        if not isinstance(self.mutates, bool):
            raise PlannerValidationError("step mutates must be a boolean")
        if self.kind is PlanStepKind.DISCOVERY:
            if self.mutates:
                raise PlannerValidationError("planning discovery step cannot mutate")
            if any(item not in _READ_ONLY_PLANNING_CAPABILITIES for item in self.capabilities):
                raise PlannerValidationError(
                    "planning discovery step may use only search-code/read-text/inspect-metadata"
                )
        elif self.mutates and not self.resource_ids:
            raise PlannerValidationError("mutating implementation step requires a resource")


@dataclass(frozen=True, slots=True)
class VerificationStep:
    verification_id: str
    kind: VerificationKind
    summary: str
    resource_ids: tuple[str, ...]
    criterion_ids: tuple[str, ...]
    capability: CapabilityName | None = None

    def __post_init__(self) -> None:
        _require_id(self.verification_id, "verification_id")
        _require_text(self.summary, "verification summary")
        if not isinstance(self.kind, VerificationKind):
            raise PlannerValidationError("verification kind must be a VerificationKind")
        _require_unique(self.resource_ids, "verification resource_ids")
        _require_unique(self.criterion_ids, "verification criterion_ids")
        if not self.criterion_ids:
            raise PlannerValidationError("verification step requires acceptance criteria")
        if self.capability is not None and not isinstance(self.capability, CapabilityName):
            raise PlannerValidationError(
                "verification capability must be a repository-owned CapabilityName"
            )


@dataclass(frozen=True, slots=True)
class MetadataPlanRequest:
    operation: MetadataOperationName
    request: MetadataMutationRequest

    def __post_init__(self) -> None:
        if not isinstance(self.operation, MetadataOperationName):
            raise PlannerValidationError("metadata plan operation must be repository-owned")
        expected_type: type[AddAttributeRequest] | type[AddTabularSectionAttributeRequest]
        if self.operation is MetadataOperationName.ADD_ATTRIBUTE:
            expected_type = AddAttributeRequest
        elif self.operation is MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE:
            expected_type = AddTabularSectionAttributeRequest
        else:
            raise PlannerValidationError("unsupported metadata plan operation")
        if not isinstance(self.request, expected_type):
            raise PlannerValidationError(
                "metadata plan request type does not match its repository-owned operation"
            )


@dataclass(frozen=True, slots=True)
class Plan:
    plan_id: str
    revision: int
    task_id: str
    task_goal: str
    rationale: str
    change_class: PlanChangeClass
    expected_mutation: ExpectedMutationClass
    resources: tuple[PlannedResource, ...]
    implementation_steps: tuple[PlanStep, ...]
    required_capabilities: tuple[CapabilityName, ...]
    preconditions: tuple[str, ...]
    risks: tuple[str, ...]
    unknowns: tuple[str, ...]
    verification_steps: tuple[VerificationStep, ...]
    acceptance_criteria: tuple[AcceptanceCriterion, ...]
    provenance_ids: tuple[str, ...]
    broad_change_justification: str | None = None
    schema_version: int = PLAN_SCHEMA_VERSION
    metadata_requests: tuple[MetadataPlanRequest, ...] = ()

    def __post_init__(self) -> None:
        if self.schema_version != PLAN_SCHEMA_VERSION:
            raise PlannerValidationError("unsupported plan schema version")
        _require_id(self.plan_id, "plan_id")
        if self.revision < 1:
            raise PlannerValidationError("plan revision must be positive")
        _require_text(self.task_id, "task_id")
        _require_text(self.task_goal, "task_goal", max_chars=8192)
        _require_text(self.rationale, "plan rationale")
        if not isinstance(self.change_class, PlanChangeClass):
            raise PlannerValidationError("change_class must be a PlanChangeClass")
        if not isinstance(self.expected_mutation, ExpectedMutationClass):
            raise PlannerValidationError("expected_mutation must be an ExpectedMutationClass")
        if not self.resources or len(self.resources) > MAX_PLAN_RESOURCES:
            raise PlannerValidationError("plan resources must be within the bounded size")
        if not self.implementation_steps or len(self.implementation_steps) > MAX_PLAN_STEPS:
            raise PlannerValidationError(
                "plan implementation steps must be within the bounded size"
            )
        if not self.verification_steps or len(self.verification_steps) > MAX_PLAN_VERIFICATIONS:
            raise PlannerValidationError("plan verification steps must be within the bounded size")
        if not self.acceptance_criteria or len(self.acceptance_criteria) > MAX_PLAN_CRITERIA:
            raise PlannerValidationError("plan acceptance criteria must be within the bounded size")
        if self.change_class is PlanChangeClass.METADATA:
            if len(self.metadata_requests) != 1:
                raise PlannerValidationError(
                    "metadata change_class requires exactly one typed metadata request"
                )
        elif self.metadata_requests:
            raise PlannerValidationError("typed metadata requests require metadata change_class")
        for item in self.metadata_requests:
            if not isinstance(item, MetadataPlanRequest):
                raise PlannerValidationError(
                    "metadata_requests must contain typed metadata requests"
                )
        for name, values in (
            ("preconditions", self.preconditions),
            ("risks", self.risks),
            ("unknowns", self.unknowns),
        ):
            if len(values) > MAX_PLAN_LIST_ITEMS:
                raise PlannerValidationError(f"{name} exceed the plan bound")
            _require_unique(values, name)
            for value in values:
                _require_text(value, name)

        _require_unique(
            tuple(item.resource_id for item in self.resources),
            "resource IDs",
        )
        _require_unique(
            tuple(item.step_id for item in self.implementation_steps),
            "step IDs",
        )
        _require_unique(
            tuple(item.verification_id for item in self.verification_steps),
            "verification IDs",
        )
        _require_unique(
            tuple(item.criterion_id for item in self.acceptance_criteria),
            "acceptance criterion IDs",
        )
        _require_unique(
            tuple(item.value for item in self.required_capabilities),
            "required capabilities",
        )
        _require_unique(self.provenance_ids, "plan provenance_ids")
        if len(self.provenance_ids) > MAX_PLAN_PROVENANCE_IDS:
            raise PlannerValidationError("plan provenance_ids exceed the plan bound")
        if self.broad_change_justification is not None:
            _require_text(
                self.broad_change_justification,
                "broad change justification",
            )

        resource_ids = {item.resource_id for item in self.resources}
        step_ids = {item.step_id for item in self.implementation_steps}
        step_index = {item.step_id: index for index, item in enumerate(self.implementation_steps)}
        seen_steps: set[str] = set()
        for step in self.implementation_steps:
            unknown_resources = sorted(set(step.resource_ids) - resource_ids)
            if unknown_resources:
                raise PlannerValidationError(
                    f"step references unknown resources: {unknown_resources}"
                )
            unknown_dependencies = sorted(set(step.depends_on) - seen_steps)
            if unknown_dependencies:
                raise PlannerValidationError("step dependencies must reference earlier plan steps")
            seen_steps.add(step.step_id)

        for resource in self.resources:
            if (
                resource.discovery_step_id is not None
                and resource.discovery_step_id not in step_ids
            ):
                raise PlannerValidationError(
                    "resource discovery_step_id must reference a plan step"
                )
            if resource.discovery_step_id is None:
                continue
            step = next(
                item
                for item in self.implementation_steps
                if item.step_id == resource.discovery_step_id
            )
            if step.kind is not PlanStepKind.DISCOVERY:
                raise PlannerValidationError(
                    "resource discovery_step_id must reference a discovery step"
                )
            if resource.resource_id not in step.resource_ids:
                raise PlannerValidationError(
                    "resource discovery step must explicitly reference the resource it establishes"
                )
            for consumer in self.implementation_steps:
                if (
                    resource.resource_id in consumer.resource_ids
                    and consumer.kind is PlanStepKind.IMPLEMENTATION
                    and step_index[resource.discovery_step_id] >= step_index[consumer.step_id]
                ):
                    raise PlannerValidationError(
                        "resource discovery step must precede its implementation step"
                    )

        mutated_resources = {
            resource_id
            for step in self.implementation_steps
            if step.kind is PlanStepKind.IMPLEMENTATION and step.mutates
            for resource_id in step.resource_ids
        }
        expected_mutated_resources = {item.resource_id for item in self.resources if item.mutating}
        if mutated_resources != expected_mutated_resources:
            raise PlannerValidationError(
                "mutating resources must exactly match resources used by "
                "mutating implementation steps"
            )

        required = set(self.required_capabilities)
        if not required:
            raise PlannerValidationError("plan requires at least one semantic capability")
        used = {
            capability for step in self.implementation_steps for capability in step.capabilities
        }
        used.update(
            item.capability for item in self.verification_steps if item.capability is not None
        )
        if used != required:
            raise PlannerValidationError(
                "required_capabilities must exactly match capabilities used by plan steps"
            )

        criterion_ids = {item.criterion_id for item in self.acceptance_criteria}
        verified: set[str] = set()
        for verification in self.verification_steps:
            unknown_resources = sorted(set(verification.resource_ids) - resource_ids)
            if unknown_resources:
                raise PlannerValidationError(
                    f"verification references unknown resources: {unknown_resources}"
                )
            unknown_criteria = sorted(set(verification.criterion_ids) - criterion_ids)
            if unknown_criteria:
                raise PlannerValidationError(
                    f"verification references unknown criteria: {unknown_criteria}"
                )
            verified.update(verification.criterion_ids)
        if verified != criterion_ids:
            raise PlannerValidationError("every acceptance criterion must have a verification step")
        for criterion in self.acceptance_criteria:
            _validate_observable_criterion(criterion)

        if self.change_class is PlanChangeClass.METADATA:
            self._validate_metadata_request_binding(step_index)

        if not any(item.kind is PlanStepKind.IMPLEMENTATION for item in self.implementation_steps):
            raise PlannerValidationError("executable plan requires an implementation step")

    def _validate_metadata_request_binding(self, step_index: dict[str, int]) -> None:
        if self.expected_mutation is not ExpectedMutationClass.CONFIGURATION_CHANGE:
            raise PlannerValidationError(
                "typed metadata request requires configuration-change mutation class"
            )
        planned = self.metadata_requests[0]
        target_resources = tuple(
            item
            for item in self.resources
            if item.mutating and item.kind is PlannedResourceKind.CONFIGURATION_TARGET
        )
        if (
            len(target_resources) != 1
            or target_resources[0].reference != planned.request.target.reference
        ):
            raise PlannerValidationError(
                "typed metadata request must exactly match one mutating configuration target"
            )
        target = target_resources[0]
        if not target.evidence_ids or target.discovery_step_id is not None:
            raise PlannerValidationError(
                "typed metadata target must be resolved to durable discovery evidence before execution"
            )
        target_id = target.resource_id
        authoring_steps = tuple(
            step
            for step in self.implementation_steps
            if step.kind is PlanStepKind.IMPLEMENTATION
            and step.mutates
            and target_id in step.resource_ids
            and CapabilityName.DUMP_OBJECTS in step.capabilities
            and CapabilityName.LOAD_CHANGES not in step.capabilities
        )
        if len(authoring_steps) != 1:
            raise PlannerValidationError(
                "typed metadata request requires one exact dump-backed authoring step"
            )
        load_steps = tuple(
            step
            for step in self.implementation_steps
            if step.kind is PlanStepKind.IMPLEMENTATION
            and step.mutates
            and target_id in step.resource_ids
            and CapabilityName.LOAD_CHANGES in step.capabilities
            and CapabilityName.DUMP_OBJECTS not in step.capabilities
        )
        if len(load_steps) != 1:
            raise PlannerValidationError(
                "typed metadata request requires one exact partial-load implementation step"
            )
        authoring = authoring_steps[0]
        loading = load_steps[0]
        if (
            authoring.step_id not in loading.depends_on
            or step_index[authoring.step_id] >= step_index[loading.step_id]
        ):
            raise PlannerValidationError(
                "metadata partial-load step must depend on the dump-backed authoring step"
            )
        required_kinds = {
            item.verification_kind for item in self.acceptance_criteria if item.required
        }
        if (
            VerificationKind.DESIGNER not in required_kinds
            or VerificationKind.DATABASE not in required_kinds
        ):
            raise PlannerValidationError(
                "typed metadata request requires Designer and database acceptance criteria"
            )


@dataclass(frozen=True, slots=True)
class PlanningResult:
    decision: PlanningDecision
    state: TaskState
    plan: Plan | None
    model_turns: int
    follow_up_calls: int
    reason: str
    model_failure: ModelFailure | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.decision, PlanningDecision):
            raise PlannerValidationError("decision must be a PlanningDecision")
        if self.model_turns < 0 or self.follow_up_calls < 0:
            raise PlannerValidationError("planner counters must be non-negative")
        _require_text(self.reason, "planning result reason")
        if self.decision is PlanningDecision.PLAN and self.plan is None:
            raise PlannerValidationError("successful planning result requires a plan")
        if self.decision is not PlanningDecision.PLAN and self.plan is not None:
            raise PlannerValidationError("non-plan result cannot carry a plan")
        if self.model_failure is not None and self.decision not in {
            PlanningDecision.BLOCKED,
            PlanningDecision.CANCELLED,
        }:
            raise PlannerValidationError(
                "model failure details are valid only for blocked/cancelled planning results"
            )


def _validate_observable_criterion(
    criterion: AcceptanceCriterion,
) -> None:
    lowered = criterion.requirement.casefold()
    if any(phrase in lowered for phrase in _TAUTOLOGICAL_CRITERION_PHRASES):
        raise PlannerValidationError(
            f"criterion {criterion.criterion_id!r} is an implementation tautology"
        )
    if criterion.verification_kind is VerificationKind.CUSTOM:
        raise PlannerValidationError(
            "planner-generated criteria must use an executable repository verification kind"
        )


def _require_id(value: str, field_name: str) -> None:
    _require_text(value, field_name, max_chars=128)
    if any(char.isspace() for char in value):
        raise PlannerValidationError(f"{field_name} must not contain whitespace")


def _require_text(
    value: str,
    field_name: str,
    *,
    max_chars: int = MAX_PLAN_TEXT_CHARS,
) -> None:
    if not isinstance(value, str) or not value.strip():
        raise PlannerValidationError(f"{field_name} must be a non-empty string")
    if len(value) > max_chars:
        raise PlannerValidationError(f"{field_name} exceeds the plan bound")


def _require_unique(
    values: tuple[str, ...],
    field_name: str,
) -> None:
    if len(values) != len(set(values)):
        raise PlannerValidationError(f"{field_name} must not contain duplicates")