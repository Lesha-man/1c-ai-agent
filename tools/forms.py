from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from typing import Protocol

from tools.onec import (
    DEFAULT_CONTROLS,
    ConfigurationTarget,
    Diagnostic,
    MutationState,
    OperationControls,
    OperationStatus,
    Retryability,
    TestScenarioId,
)
from tools.workspace import WorkspacePath


class FormOperationName(StrEnum):
    ANALYZE_FORM = "analyze_form"
    ADD_BOUND_INPUT_FIELD = "add_bound_input_field"
    ADD_BOUND_INPUT_GROUP = "add_bound_input_group"
    ATTEST_BOUND_INPUT_FIELD = "attest_bound_input_field"


class FormFailureKind(StrEnum):
    INVALID_REQUEST = "invalid_request"
    TARGET_NOT_FOUND = "target_not_found"
    METADATA_BINDING_MISSING = "metadata_binding_missing"
    METADATA_BINDING_AMBIGUOUS = "metadata_binding_ambiguous"
    DUPLICATE_CONTROL = "duplicate_control"
    UNSUPPORTED_LAYOUT = "unsupported_layout"
    SOURCE_VALIDATION = "source_validation"
    ANALYSIS_FAILED = "analysis_failed"
    EDITOR_STARTUP = "editor_startup"
    EDITOR_FAILED = "editor_failed"
    VALIDATION_FAILED = "validation_failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    UNKNOWN_STATE = "unknown_state"


_OBJECT_SOURCE_DIRECTORIES = {"Catalog": "Catalogs", "Document": "Documents"}
_MANAGED_FORM_SCENARIO_PREFIX = "managed-form-field:"


@dataclass(frozen=True, slots=True)
class AddBoundInputFieldRequest:
    target: ConfigurationTarget
    form_name: str
    control_name: str
    attribute_name: str
    parent: str | None = None
    after: str | None = None
    group_name: str | None = None

    def __post_init__(self) -> None:
        if self.target.child_path:
            raise ValueError("form edit target must be a top-level metadata object")
        for label, text in (
            ("form_name", self.form_name),
            ("control_name", self.control_name),
            ("attribute_name", self.attribute_name),
        ):
            if not _is_identifier(text):
                raise ValueError(f"{label} must be a portable 1C identifier")
        for label, optional_text in (
            ("parent", self.parent),
            ("after", self.after),
            ("group_name", self.group_name),
        ):
            if optional_text is not None and not _is_identifier(optional_text):
                raise ValueError(f"{label} must be a portable 1C identifier when present")

    @property
    def data_path(self) -> str:
        return f"Объект.{self.attribute_name}"

    @property
    def edit_operation(self) -> FormOperationName:
        return (
            FormOperationName.ADD_BOUND_INPUT_GROUP
            if self.group_name is not None
            else FormOperationName.ADD_BOUND_INPUT_FIELD
        )


@dataclass(frozen=True, slots=True)
class FormControl:
    name: str
    kind: str
    data_path: str | None = None

    def __post_init__(self) -> None:
        if not _is_identifier(self.name):
            raise ValueError("form control name must be a portable 1C identifier")
        if not self.kind.strip():
            raise ValueError("form control kind must not be empty")
        if self.data_path is not None and not self.data_path.strip():
            raise ValueError("form control data_path must not be blank")


@dataclass(frozen=True, slots=True)
class FormAnalysis:
    target: ConfigurationTarget
    form_name: str
    source_path: WorkspacePath
    source_sha256: str
    controls: tuple[FormControl, ...]

    def __post_init__(self) -> None:
        _validate_sha256(self.source_sha256, "form analysis source_sha256")
        names = tuple(item.name.casefold() for item in self.controls)
        if len(names) != len(set(names)):
            raise ValueError("form analysis controls must have unique case-insensitive names")


@dataclass(frozen=True, slots=True)
class FormToolScript:
    skill_id: str
    script_path: str
    script_sha256: str

    def __post_init__(self) -> None:
        if not self.skill_id.strip() or not self.script_path.strip():
            raise ValueError("form tool script identity fields must not be empty")
        _validate_sha256(self.script_sha256, "form tool script digest")


@dataclass(frozen=True, slots=True)
class FormToolProvenance:
    repository: str
    revision: str
    scripts: tuple[FormToolScript, ...]

    def __post_init__(self) -> None:
        if not self.repository.strip():
            raise ValueError("form tool repository must not be empty")
        if len(self.revision) != 40 or any(
            char not in "0123456789abcdef" for char in self.revision
        ):
            raise ValueError("form tool revision must be a lowercase git SHA")
        if not self.scripts:
            raise ValueError("form tool provenance requires scripts")
        identities = tuple((item.skill_id, item.script_path) for item in self.scripts)
        if len(identities) != len(set(identities)):
            raise ValueError("form tool provenance contains duplicate scripts")

    @property
    def attestation_id(self) -> str:
        material = [self.repository, self.revision]
        for item in self.scripts:
            material.extend((item.skill_id, item.script_path, item.script_sha256))
        digest = hashlib.sha256("\x00".join(material).encode()).hexdigest()
        return f"form-tool:sha256:{digest}"


@dataclass(frozen=True, slots=True)
class FormFailure:
    kind: FormFailureKind
    message: str
    retryability: Retryability
    mutation_state: MutationState = MutationState.NOT_MUTATED

    def __post_init__(self) -> None:
        if not self.message.strip():
            raise ValueError("form failure message must not be empty")
        if len(self.message) > 4096:
            raise ValueError("form failure message exceeds the contract bound")
        if self.kind is FormFailureKind.UNKNOWN_STATE:
            if self.mutation_state is not MutationState.UNKNOWN:
                raise ValueError("unknown form failure requires unknown mutation state")
        elif self.mutation_state is MutationState.UNKNOWN:
            raise ValueError("unknown form mutation state requires UNKNOWN_STATE failure")


@dataclass(frozen=True, slots=True)
class FormEditReceipt:
    target: ConfigurationTarget
    form_name: str
    control_name: str
    data_path: str
    source_path: WorkspacePath
    before_sha256: str
    after_sha256: str
    provenance: FormToolProvenance
    group_name: str | None = None

    def __post_init__(self) -> None:
        _validate_sha256(self.before_sha256, "before_sha256")
        _validate_sha256(self.after_sha256, "after_sha256")
        if self.before_sha256 == self.after_sha256:
            raise ValueError("successful form edit receipt must describe a material change")
        if not self.data_path.startswith("Объект.") or not self.data_path.removeprefix("Объект."):
            raise ValueError("form edit receipt data_path must be a non-empty Объект binding")


@dataclass(frozen=True, slots=True)
class FormAttestation:
    target: ConfigurationTarget
    form_name: str
    control_name: str
    data_path: str
    source_path: WorkspacePath
    source_sha256: str
    tool_attestation: str
    group_name: str | None = None

    def __post_init__(self) -> None:
        _validate_sha256(self.source_sha256, "form attestation source_sha256")
        if not self.tool_attestation.startswith("form-tool:sha256:"):
            raise ValueError("form attestation requires an opaque tool attestation")


@dataclass(frozen=True, slots=True)
class FormAnalysisResult:
    operation: FormOperationName
    status: OperationStatus
    duration_seconds: float
    request: AddBoundInputFieldRequest
    analysis: FormAnalysis | None = None
    diagnostics: tuple[Diagnostic, ...] = ()
    failure: FormFailure | None = None

    def __post_init__(self) -> None:
        _validate_result(
            self.operation,
            FormOperationName.ANALYZE_FORM,
            self.status,
            self.duration_seconds,
            self.analysis,
            self.failure,
            read_only=True,
        )

    @property
    def succeeded(self) -> bool:
        return self.status is OperationStatus.SUCCEEDED


@dataclass(frozen=True, slots=True)
class FormEditResult:
    operation: FormOperationName
    status: OperationStatus
    duration_seconds: float
    request: AddBoundInputFieldRequest
    receipt: FormEditReceipt | None = None
    diagnostics: tuple[Diagnostic, ...] = ()
    failure: FormFailure | None = None

    def __post_init__(self) -> None:
        _validate_result(
            self.operation,
            self.request.edit_operation,
            self.status,
            self.duration_seconds,
            self.receipt,
            self.failure,
        )

    @property
    def succeeded(self) -> bool:
        return self.status is OperationStatus.SUCCEEDED


@dataclass(frozen=True, slots=True)
class FormAttestationResult:
    operation: FormOperationName
    status: OperationStatus
    duration_seconds: float
    request: AddBoundInputFieldRequest
    attestation: FormAttestation | None = None
    diagnostics: tuple[Diagnostic, ...] = ()
    failure: FormFailure | None = None

    def __post_init__(self) -> None:
        _validate_result(
            self.operation,
            FormOperationName.ATTEST_BOUND_INPUT_FIELD,
            self.status,
            self.duration_seconds,
            self.attestation,
            self.failure,
            read_only=True,
        )

    @property
    def succeeded(self) -> bool:
        return self.status is OperationStatus.SUCCEEDED


@dataclass(frozen=True, slots=True)
class FormCapability:
    operation: FormOperationName
    available: bool
    supported_object_types: tuple[str, ...]
    provenance: FormToolProvenance | None = None
    unavailable_reason: str | None = None

    def __post_init__(self) -> None:
        if self.available:
            if self.provenance is None or self.unavailable_reason is not None:
                raise ValueError("available form capability requires provenance only")
            if not self.supported_object_types:
                raise ValueError("available form capability requires explicit supported scope")
        elif not (self.unavailable_reason or "").strip():
            raise ValueError("unavailable form capability requires a reason")


@dataclass(frozen=True, slots=True)
class FormCapabilityManifest:
    capabilities: tuple[FormCapability, ...]

    def __post_init__(self) -> None:
        operations = tuple(item.operation for item in self.capabilities)
        if len(operations) != len(set(operations)):
            raise ValueError("form capability manifest contains duplicate operations")

    def get(self, operation: FormOperationName) -> FormCapability | None:
        return next((item for item in self.capabilities if item.operation is operation), None)


class FormTools(Protocol):
    def capabilities(self) -> FormCapabilityManifest: ...

    async def analyze_form(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormAnalysisResult: ...

    async def add_bound_input_field(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormEditResult: ...

    async def add_bound_input_group(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormEditResult: ...

    async def attest_bound_input_field(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormAttestationResult: ...


def managed_form_test_scenario_id(request: AddBoundInputFieldRequest) -> TestScenarioId:
    child_path = (
        (
            "Form",
            request.form_name,
            "InputField",
            request.control_name,
            "Attribute",
            request.attribute_name,
        )
        if request.group_name is None
        else (
            "Form",
            request.form_name,
            "Group",
            request.group_name,
            "InputField",
            request.control_name,
            "Attribute",
            request.attribute_name,
        )
    )
    target = ConfigurationTarget(
        request.target.object_type,
        request.target.name,
        child_path,
    )
    return TestScenarioId(f"{_MANAGED_FORM_SCENARIO_PREFIX}{target.reference}")


def parse_managed_form_test_scenario(
    scenario: TestScenarioId,
) -> AddBoundInputFieldRequest | None:
    value = scenario.value
    if not value.startswith(_MANAGED_FORM_SCENARIO_PREFIX):
        return None
    reference = value.removeprefix(_MANAGED_FORM_SCENARIO_PREFIX)
    segments = reference.split(".")
    group_name: str | None = None
    if len(segments) == 8:
        (
            object_type,
            name,
            form_marker,
            form_name,
            control_marker,
            control_name,
            attr_marker,
            attr,
        ) = segments
        if form_marker != "Form" or control_marker != "InputField" or attr_marker != "Attribute":
            return None
    elif len(segments) == 10:
        (
            object_type,
            name,
            form_marker,
            form_name,
            group_marker,
            group_name,
            control_marker,
            control_name,
            attr_marker,
            attr,
        ) = segments
        if (
            form_marker != "Form"
            or group_marker != "Group"
            or control_marker != "InputField"
            or attr_marker != "Attribute"
        ):
            return None
    else:
        return None
    try:
        request = AddBoundInputFieldRequest(
            ConfigurationTarget(object_type, name),
            form_name,
            control_name,
            attr,
            group_name=group_name,
        )
    except ValueError:
        return None
    if managed_form_test_scenario_id(request) != scenario:
        return None
    return request


def form_source_path(target: ConfigurationTarget, form_name: str) -> WorkspacePath:
    if target.child_path:
        raise ValueError("form source path requires a top-level target")
    if not _is_identifier(form_name):
        raise ValueError("form name must be a portable 1C identifier")
    directory = _OBJECT_SOURCE_DIRECTORIES.get(target.object_type)
    if directory is None:
        raise ValueError(f"unsupported form object type: {target.object_type}")
    return WorkspacePath(f"{directory}/{target.name}/Forms/{form_name}/Ext/Form.xml")


def object_source_path(target: ConfigurationTarget) -> WorkspacePath:
    if target.child_path:
        raise ValueError("object source path requires a top-level target")
    directory = _OBJECT_SOURCE_DIRECTORIES.get(target.object_type)
    if directory is None:
        raise ValueError(f"unsupported form object type: {target.object_type}")
    return WorkspacePath(f"{directory}/{target.name}.xml")


def _is_identifier(value: str) -> bool:
    if not isinstance(value, str) or not value or len(value) > 128:
        return False
    first = value[0]
    if first != "_" and not first.isalpha():
        return False
    return all(char == "_" or char.isalpha() or char.isdigit() for char in value[1:])


def _validate_sha256(value: str, label: str) -> None:
    if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise ValueError(f"{label} must be SHA-256")


def _validate_result(
    operation: FormOperationName,
    expected_operation: FormOperationName,
    status: OperationStatus,
    duration_seconds: float,
    value: object | None,
    failure: FormFailure | None,
    *,
    read_only: bool = False,
) -> None:
    if operation is not expected_operation:
        raise ValueError(f"form result requires {expected_operation.value} operation")
    if not isfinite(duration_seconds) or duration_seconds < 0:
        raise ValueError("form operation duration must be finite and non-negative")
    if status is OperationStatus.SUCCEEDED:
        if value is None or failure is not None:
            raise ValueError("successful form operation requires evidence and no failure")
    elif failure is None:
        raise ValueError("non-success form operation requires structured failure")
    if status is OperationStatus.UNKNOWN:
        if read_only:
            raise ValueError("read-only form operation cannot have unknown mutation state")
        if failure is None or failure.kind is not FormFailureKind.UNKNOWN_STATE:
            raise ValueError("unknown form result requires UNKNOWN_STATE failure")


__all__ = [
    "AddBoundInputFieldRequest",
    "FormAnalysis",
    "FormAnalysisResult",
    "FormAttestation",
    "FormAttestationResult",
    "FormCapability",
    "FormCapabilityManifest",
    "FormControl",
    "FormEditReceipt",
    "FormEditResult",
    "FormFailure",
    "FormFailureKind",
    "FormOperationName",
    "FormToolProvenance",
    "FormToolScript",
    "FormTools",
    "form_source_path",
    "managed_form_test_scenario_id",
    "object_source_path",
    "parse_managed_form_test_scenario",
]
