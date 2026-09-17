from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from typing import Protocol, TypeAlias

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


class MetadataOperationName(StrEnum):
    ADD_ATTRIBUTE = "add_attribute"
    ADD_TABULAR_SECTION_ATTRIBUTE = "add_tabular_section_attribute"


class MetadataScalarKind(StrEnum):
    STRING = "string"
    NUMBER = "number"
    BOOLEAN = "boolean"


class MetadataFailureKind(StrEnum):
    INVALID_REQUEST = "invalid_request"
    TARGET_NOT_FOUND = "target_not_found"
    DUPLICATE_ATTRIBUTE = "duplicate_attribute"
    SOURCE_VALIDATION = "source_validation"
    EDITOR_STARTUP = "editor_startup"
    EDITOR_FAILED = "editor_failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    UNKNOWN_STATE = "unknown_state"


_OBJECT_SOURCE_DIRECTORIES = {
    "Catalog": "Catalogs",
    "Document": "Documents",
}


@dataclass(frozen=True, slots=True)
class MetadataAttributeType:
    kind: MetadataScalarKind
    string_length: int | None = None
    number_digits: int | None = None
    number_fraction_digits: int | None = None

    def __post_init__(self) -> None:
        if self.kind is MetadataScalarKind.STRING:
            if self.string_length is None or not 1 <= self.string_length <= 1024:
                raise ValueError("string metadata attribute length must be between 1 and 1024")
            if self.number_digits is not None or self.number_fraction_digits is not None:
                raise ValueError("string metadata type cannot carry number qualifiers")
            return
        if self.kind is MetadataScalarKind.NUMBER:
            if self.number_digits is None or not 1 <= self.number_digits <= 31:
                raise ValueError("number metadata attribute digits must be between 1 and 31")
            fraction = self.number_fraction_digits
            if fraction is None or not 0 <= fraction <= self.number_digits:
                raise ValueError("number fraction digits must be between 0 and total digits")
            if self.string_length is not None:
                raise ValueError("number metadata type cannot carry string length")
            return
        if any(
            value is not None
            for value in (self.string_length, self.number_digits, self.number_fraction_digits)
        ):
            raise ValueError("boolean metadata type cannot carry qualifiers")

    @classmethod
    def string(cls, length: int = 100) -> MetadataAttributeType:
        return cls(MetadataScalarKind.STRING, string_length=length)

    @classmethod
    def number(cls, digits: int = 15, fraction_digits: int = 2) -> MetadataAttributeType:
        return cls(
            MetadataScalarKind.NUMBER,
            number_digits=digits,
            number_fraction_digits=fraction_digits,
        )

    @classmethod
    def boolean(cls) -> MetadataAttributeType:
        return cls(MetadataScalarKind.BOOLEAN)

    @property
    def upstream_spec(self) -> str:
        if self.kind is MetadataScalarKind.STRING:
            assert self.string_length is not None
            return f"String({self.string_length})"
        if self.kind is MetadataScalarKind.NUMBER:
            assert self.number_digits is not None
            assert self.number_fraction_digits is not None
            return f"Number({self.number_digits},{self.number_fraction_digits})"
        return "Boolean"


@dataclass(frozen=True, slots=True)
class MetadataAttributeDefinition:
    name: str
    value_type: MetadataAttributeType

    def __post_init__(self) -> None:
        if not _is_metadata_identifier(self.name):
            raise ValueError("metadata attribute name must be a portable 1C identifier")

    @property
    def upstream_value(self) -> str:
        return f"{self.name}: {self.value_type.upstream_spec}"


@dataclass(frozen=True, slots=True)
class AddAttributeRequest:
    target: ConfigurationTarget
    attribute: MetadataAttributeDefinition

    def __post_init__(self) -> None:
        if self.target.child_path:
            raise ValueError("add-attribute target must be a top-level metadata object")


@dataclass(frozen=True, slots=True)
class AddTabularSectionAttributeRequest:
    target: ConfigurationTarget
    tabular_section: str
    attribute: MetadataAttributeDefinition

    def __post_init__(self) -> None:
        if self.target.child_path:
            raise ValueError(
                "add-tabular-section-attribute target must be a top-level metadata object"
            )
        if not _is_metadata_identifier(self.tabular_section):
            raise ValueError("tabular section name must be a portable 1C identifier")

    @property
    def upstream_value(self) -> str:
        return f"{self.tabular_section}.{self.attribute.upstream_value}"


MetadataMutationRequest: TypeAlias = AddAttributeRequest | AddTabularSectionAttributeRequest


@dataclass(frozen=True, slots=True)
class MetadataToolProvenance:
    repository: str
    revision: str
    skill_id: str
    script_path: str
    script_sha256: str

    def __post_init__(self) -> None:
        if not all(
            value.strip()
            for value in (
                self.repository,
                self.revision,
                self.skill_id,
                self.script_path,
                self.script_sha256,
            )
        ):
            raise ValueError("metadata tool provenance fields must not be empty")
        if len(self.revision) != 40 or any(
            char not in "0123456789abcdef" for char in self.revision
        ):
            raise ValueError("metadata tool revision must be a lowercase git SHA")
        if len(self.script_sha256) != 64 or any(
            char not in "0123456789abcdef" for char in self.script_sha256
        ):
            raise ValueError("metadata tool script digest must be SHA-256")

    @property
    def attestation_id(self) -> str:
        material = (
            f"{self.repository}\x00{self.revision}\x00{self.skill_id}\x00"
            f"{self.script_path}\x00{self.script_sha256}"
        ).encode()
        return f"metadata-tool:sha256:{hashlib.sha256(material).hexdigest()}"


@dataclass(frozen=True, slots=True)
class MetadataFailure:
    kind: MetadataFailureKind
    message: str
    retryability: Retryability
    mutation_state: MutationState = MutationState.NOT_MUTATED

    def __post_init__(self) -> None:
        if not self.message.strip():
            raise ValueError("metadata failure message must not be empty")
        if len(self.message) > 4096:
            raise ValueError("metadata failure message exceeds the contract bound")
        if self.kind is MetadataFailureKind.UNKNOWN_STATE:
            if self.mutation_state is not MutationState.UNKNOWN:
                raise ValueError("unknown metadata failure requires unknown mutation state")
        elif self.mutation_state is MutationState.UNKNOWN:
            raise ValueError("unknown metadata mutation state requires UNKNOWN_STATE failure")


@dataclass(frozen=True, slots=True)
class MetadataEditReceipt:
    target: ConfigurationTarget
    attribute: MetadataAttributeDefinition
    source_path: WorkspacePath
    before_sha256: str
    after_sha256: str
    provenance: MetadataToolProvenance
    tabular_section: str | None = None

    def __post_init__(self) -> None:
        for label, value in (
            ("before_sha256", self.before_sha256),
            ("after_sha256", self.after_sha256),
        ):
            if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
                raise ValueError(f"{label} must be SHA-256")
        if self.before_sha256 == self.after_sha256:
            raise ValueError("successful metadata edit receipt must describe a material change")
        if self.tabular_section is not None and not _is_metadata_identifier(self.tabular_section):
            raise ValueError("receipt tabular section must be a portable 1C identifier")


@dataclass(frozen=True, slots=True)
class MetadataAttributeAttestation:
    target: ConfigurationTarget
    attribute: MetadataAttributeDefinition
    source_path: WorkspacePath
    source_sha256: str
    tool_attestation: str
    tabular_section: str | None = None

    def __post_init__(self) -> None:
        if len(self.source_sha256) != 64 or any(
            char not in "0123456789abcdef" for char in self.source_sha256
        ):
            raise ValueError("metadata attestation source_sha256 must be SHA-256")
        if not self.tool_attestation.startswith("metadata-tool:sha256:"):
            raise ValueError("metadata attestation requires an opaque tool attestation")
        if self.tabular_section is not None and not _is_metadata_identifier(self.tabular_section):
            raise ValueError("attestation tabular section must be a portable 1C identifier")


@dataclass(frozen=True, slots=True)
class MetadataEditResult:
    operation: MetadataOperationName
    status: OperationStatus
    duration_seconds: float
    request: MetadataMutationRequest
    receipt: MetadataEditReceipt | None = None
    diagnostics: tuple[Diagnostic, ...] = ()
    failure: MetadataFailure | None = None

    def __post_init__(self) -> None:
        if not isfinite(self.duration_seconds) or self.duration_seconds < 0:
            raise ValueError("metadata edit duration must be finite and non-negative")
        if self.status is OperationStatus.SUCCEEDED:
            if self.receipt is None or self.failure is not None:
                raise ValueError("successful metadata edit requires receipt and no failure")
        elif self.failure is None:
            raise ValueError("non-success metadata edit requires structured failure")
        if self.status is OperationStatus.UNKNOWN and (
            self.failure is None or self.failure.kind is not MetadataFailureKind.UNKNOWN_STATE
        ):
            raise ValueError("unknown metadata result requires UNKNOWN_STATE failure")

    @property
    def succeeded(self) -> bool:
        return self.status is OperationStatus.SUCCEEDED


@dataclass(frozen=True, slots=True)
class MetadataAttestationResult:
    operation: MetadataOperationName
    status: OperationStatus
    duration_seconds: float
    request: MetadataMutationRequest
    attestation: MetadataAttributeAttestation | None = None
    diagnostics: tuple[Diagnostic, ...] = ()
    failure: MetadataFailure | None = None

    def __post_init__(self) -> None:
        if not isfinite(self.duration_seconds) or self.duration_seconds < 0:
            raise ValueError("metadata attestation duration must be finite and non-negative")
        if self.status is OperationStatus.SUCCEEDED:
            if self.attestation is None or self.failure is not None:
                raise ValueError("successful metadata attestation requires evidence and no failure")
        elif self.failure is None:
            raise ValueError("non-success metadata attestation requires structured failure")
        if self.status is OperationStatus.UNKNOWN:
            raise ValueError("read-only metadata attestation cannot have unknown mutation state")

    @property
    def succeeded(self) -> bool:
        return self.status is OperationStatus.SUCCEEDED


@dataclass(frozen=True, slots=True)
class MetadataCapability:
    operation: MetadataOperationName
    available: bool
    supported_object_types: tuple[str, ...]
    supported_scalar_types: tuple[MetadataScalarKind, ...]
    provenance: MetadataToolProvenance | None = None
    unavailable_reason: str | None = None

    def __post_init__(self) -> None:
        if self.available:
            if self.provenance is None or self.unavailable_reason is not None:
                raise ValueError("available metadata capability requires provenance only")
            if not self.supported_object_types or not self.supported_scalar_types:
                raise ValueError("available metadata capability requires explicit supported scope")
        elif not (self.unavailable_reason or "").strip():
            raise ValueError("unavailable metadata capability requires a reason")


@dataclass(frozen=True, slots=True)
class MetadataCapabilityManifest:
    capabilities: tuple[MetadataCapability, ...]

    def __post_init__(self) -> None:
        operations = [item.operation for item in self.capabilities]
        if len(operations) != len(set(operations)):
            raise ValueError("metadata capability manifest contains duplicate operations")

    def get(self, operation: MetadataOperationName) -> MetadataCapability | None:
        return next((item for item in self.capabilities if item.operation is operation), None)


class MetadataTools(Protocol):
    def capabilities(self) -> MetadataCapabilityManifest: ...

    async def add_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataEditResult: ...

    async def attest_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataAttestationResult: ...

    async def add_tabular_section_attribute(
        self,
        request: AddTabularSectionAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataEditResult: ...

    async def attest_tabular_section_attribute(
        self,
        request: AddTabularSectionAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataAttestationResult: ...


def metadata_root_source_path(target: ConfigurationTarget) -> WorkspacePath:
    if target.child_path:
        raise ValueError("metadata root source path requires a top-level target")
    directory = _OBJECT_SOURCE_DIRECTORIES.get(target.object_type)
    if directory is None:
        raise ValueError(f"unsupported metadata object type: {target.object_type}")
    return WorkspacePath(f"{directory}/{target.name}.xml")


def _is_metadata_identifier(value: str) -> bool:
    if not value or len(value) > 128:
        return False
    first = value[0]
    if first != "_" and not first.isalpha():
        return False
    return all(char == "_" or char.isalpha() or char.isdigit() for char in value[1:])


__all__ = [
    "AddAttributeRequest",
    "AddTabularSectionAttributeRequest",
    "MetadataAttestationResult",
    "MetadataAttributeAttestation",
    "MetadataAttributeDefinition",
    "MetadataAttributeType",
    "MetadataCapability",
    "MetadataCapabilityManifest",
    "MetadataEditReceipt",
    "MetadataEditResult",
    "MetadataFailure",
    "MetadataFailureKind",
    "MetadataMutationRequest",
    "MetadataOperationName",
    "MetadataScalarKind",
    "MetadataToolProvenance",
    "MetadataTools",
    "metadata_root_source_path",
]
