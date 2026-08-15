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
)
from tools.workspace import WorkspacePath


class FormOperationName(StrEnum):
    ANALYZE_FORM = "analyze_form"
    ADD_BOUND_INPUT_FIELD = "add_bound_input_field"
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


_OBJECT_SOURCE_DIRECTORIES = {
    "Catalog": "Catalogs",
    "Document": "Documents",
}


@dataclass(frozen=True, slots=True)
class AddBoundInputFieldRequest:
    target: ConfigurationTarget
    form_name: str
    control_name: str
    attribute_name: str
    parent: str | None = None
    after: str | None = None

    def __post_init__(self) -> None:
        if self.target.child_path:
            raise ValueError("form edit target must be a top-level metadata object")
        for label, value in (
            ("form_name", self.form_name),
            ("control_name", self.control_name),
            ("attribute_name", self.attribute_name),
        ):
            if not _is_identifier(value):
                raise ValueError(f"{label} must be a portable 1C identifier")
        for label, value in (("parent", self.parent), ("after", self.after)):
            if value is not None and not _is_identifier(value):
                raise ValueError(f"{label} must be a portable 1C identifier when present")

    @property
    def data_path(self) -> str:
        return f"Object.{self.attribute_name}"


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
        if len(self.source_sha256) != 64 or any(
            char not in "0123456789abcdef" for char in self.source_sha256
        ):
            raise ValueError("form analysis source_sha256 must be SHA-256")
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
        if len(self.script_sha256) != 64 or any(
            char not in "0123456789abcdef" for char in self.script_sha256
        ):
            raise ValueError("form tool script digest must be SHA-256")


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
        return "form-tool:sha256:" + hashlib.sha256("\x00".join(material).encode()).hexdigest()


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
class FormAnalysisResult:
    operation: FormOperationName
    status: OperationStatus
    duration_seconds: float
    request: AddBoundInputFieldRequest
    analysis: FormAnalysis | None = None
    diagnostics: tuple[Diagnostic, ...] = ()
    failure: FormFailure | None = None

    def __post_init__(self) -> None:
        _validate_duration(self.duration_seconds)
        if self.operation is not FormOperationName.ANALYZE_FORM:
            raise ValueError("form analysis result requires analyze_form operation")
        _validate_result_state(self.status, self.analysis, self.failure, read_only=True)

    @property
    def succeeded(self) -> bool:
        return self.status is OperationStatus.SUCCEEDED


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

    def __post_init__(self) -> None:
        for label, value in (("before_sha256", self.before_sha256), ("after_sha256", self.after_sha256)):
            if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
                raise ValueError(f"{label} must be SHA-256")
        if self.before_sha256 == self.after_sha256:
            raise ValueError("successful form edit receipt must describe a material change")
        if not self.data_path.startswith("Object.") or not self.data_path.removeprefix("Object."):
            raise ValueError("form edit receipt data_path must be a non-empty Object binding")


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
        _validate_duration(self.duration_seconds)
        if self.operation is not FormOperationName.ADD_BOUND_INPUT_FIELD:
            raise ValueError("form edit result requires add_bound_input_field operation")
        _validate_result_state(self.status, self.receipt, self.failure)

    @property
    def succeeded(self) -> bool:
        return self.status is OperationStatus.SUCCEEDED


@dataclass(frozen=True, slots=True)
class FormAttestation:
    target: ConfigurationTarget
    form_name: str
    control_name: str
    data_path: str
    source_path: WorkspacePath
    source_sha256: str
    tool_attestation: str

    def __post_init__(self) -> None:
        if len(self.source_sha256) != 64 or any(
            char not in "0123456789abcdef" for char in self.source_sha256
        ):
            raise ValueError("form attestation source_sha256 must be SHA-256")
        if not self.tool_attestation.startswith("form-tool:sha256:"):
            raise ValueError("form attestation requires an opaque tool attestation")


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
        _validate_duration(self.duration_seconds)
        if self.operation is not FormOperationName.ATTEST_BOUND_INPUT_FIELD:
            raise ValueError("form attestation result requires attest_bound_input_field operation")
        _validate_result_state(self.status, self.attestation, self.failure, read_only=True)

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

    async def attest_bound_input_field(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormAttestationResult: ...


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


def _validate_duration(value: float) -> None:
    if not isfinite(value) or value < 0:
        raise ValueError("form operation duration must be finite and non-negative")


def _validate_result_state(
    status: OperationStatus,
    value: object | None,
    failure: FormFailure | None,
    *,
    read_only: bool = False,
) -> None:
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
    "object_source_path",
]
