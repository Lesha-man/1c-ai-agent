from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from tools.onec import (
    DEFAULT_CONTROLS,
    ConfigurationTarget,
    OperationControls,
    OperationResult,
    SourcePath,
)

MAX_METADATA_MEMBERS = 128
MAX_TABULAR_SECTIONS = 32
MAX_TABULAR_ATTRIBUTES = 64
MAX_METADATA_FORMS = 32
MAX_METADATA_MODULES = 32
MAX_METADATA_RECORDERS = 32
MAX_METADATA_NAME_CHARS = 128
MAX_METADATA_VALUE_CHARS = 512
MAX_SOURCE_REVISION_CHARS = 512
MAX_TYPE_SUMMARY_CHARS = 256


class MetadataObjectKind(str, Enum):
    CATALOG = "Catalog"
    DOCUMENT = "Document"
    INFORMATION_REGISTER = "InformationRegister"
    ACCUMULATION_REGISTER = "AccumulationRegister"
    COMMON_MODULE = "CommonModule"


class MetadataOwnership(str, Enum):
    BASE = "base"
    EXTENSION = "extension"


class MetadataMemberKind(str, Enum):
    ATTRIBUTE = "attribute"
    DIMENSION = "dimension"
    RESOURCE = "resource"


class MetadataInspectionFailureKind(str, Enum):
    NOT_FOUND = "not_found"
    AMBIGUOUS = "ambiguous"
    UNSUPPORTED_KIND = "unsupported_kind"
    UNSUPPORTED_PROPERTY = "unsupported_property"
    MALFORMED_SOURCE = "malformed_source"
    SOURCE_UNAVAILABLE = "source_unavailable"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class MetadataInspectionRequest:
    target: ConfigurationTarget
    ownership: MetadataOwnership | None = None

    def __post_init__(self) -> None:
        if self.target.child_path:
            raise ValueError("metadata inspection targets one top-level metadata object")
        if len(self.target.object_type) > MAX_METADATA_NAME_CHARS:
            raise ValueError("metadata inspection object type exceeds the contract bound")
        if len(self.target.name) > MAX_METADATA_NAME_CHARS:
            raise ValueError("metadata inspection object name exceeds the contract bound")
        if self.ownership is not None and not isinstance(self.ownership, MetadataOwnership):
            raise TypeError("metadata inspection ownership must be MetadataOwnership or null")


@dataclass(frozen=True, slots=True)
class MetadataMember:
    name: str
    kind: MetadataMemberKind
    type_summary: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _segment(self.name, "metadata member name"))
        if self.type_summary is not None:
            summary = self.type_summary.strip()
            if not summary:
                raise ValueError("metadata member type_summary must be non-empty when present")
            if len(summary) > MAX_TYPE_SUMMARY_CHARS:
                raise ValueError("metadata member type_summary exceeds the contract bound")
            object.__setattr__(self, "type_summary", summary)


@dataclass(frozen=True, slots=True)
class MetadataTabularSection:
    name: str
    attributes: tuple[MetadataMember, ...]
    omitted_attribute_count: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _segment(self.name, "tabular section name"))
        if any(item.kind is not MetadataMemberKind.ATTRIBUTE for item in self.attributes):
            raise ValueError("tabular section members must be attributes")
        if len(self.attributes) > MAX_TABULAR_ATTRIBUTES:
            raise ValueError("tabular section exceeds the attribute bound")
        if self.omitted_attribute_count < 0:
            raise ValueError("omitted_attribute_count must be non-negative")
        _require_unique_names(self.attributes, "tabular section attribute")


@dataclass(frozen=True, slots=True)
class MetadataModule:
    name: str
    source_path: SourcePath
    source_sha256: str
    owner: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _segment(self.name, "module name"))
        if self.owner is not None:
            object.__setattr__(self, "owner", _segment(self.owner, "module owner"))
        object.__setattr__(
            self,
            "source_sha256",
            _sha256(self.source_sha256, "module source_sha256"),
        )

    @property
    def identity(self) -> str:
        return self.name if self.owner is None else f"{self.owner}.{self.name}"


@dataclass(frozen=True, slots=True)
class CommonModuleExecution:
    global_: bool | None
    client_managed_application: bool | None
    server: bool | None
    external_connection: bool | None
    client_ordinary_application: bool | None
    server_call: bool | None
    privileged: bool | None
    return_values_reuse: str | None

    def __post_init__(self) -> None:
        if self.return_values_reuse is not None:
            object.__setattr__(
                self,
                "return_values_reuse",
                _bounded_value(self.return_values_reuse, "return_values_reuse"),
            )


@dataclass(frozen=True, slots=True)
class MetadataInspectionProvenance:
    source_path: SourcePath
    source_revision: str
    source_sha256: str

    def __post_init__(self) -> None:
        revision = self.source_revision.strip()
        if not revision:
            raise ValueError("metadata inspection source revision must not be empty")
        if len(revision) > MAX_SOURCE_REVISION_CHARS:
            raise ValueError("metadata inspection source revision exceeds the contract bound")
        object.__setattr__(self, "source_revision", revision)
        object.__setattr__(
            self,
            "source_sha256",
            _sha256(self.source_sha256, "source_sha256"),
        )


@dataclass(frozen=True, slots=True)
class MetadataInspection:
    target: ConfigurationTarget
    object_kind: MetadataObjectKind
    ownership: MetadataOwnership
    provenance: MetadataInspectionProvenance
    attributes: tuple[MetadataMember, ...] = ()
    tabular_sections: tuple[MetadataTabularSection, ...] = ()
    dimensions: tuple[MetadataMember, ...] = ()
    resources: tuple[MetadataMember, ...] = ()
    forms: tuple[str, ...] = ()
    modules: tuple[MetadataModule, ...] = ()
    periodicity: str | None = None
    write_mode: str | None = None
    register_type: str | None = None
    recorders: tuple[str, ...] = ()
    common_module_execution: CommonModuleExecution | None = None
    omitted_member_count: int = 0

    def __post_init__(self) -> None:
        if self.target.object_type != self.object_kind.value:
            raise ValueError(
                "metadata inspection target kind does not match normalized object kind"
            )
        if len(self.attributes) > MAX_METADATA_MEMBERS:
            raise ValueError("metadata inspection attributes exceed the contract bound")
        if len(self.dimensions) > MAX_METADATA_MEMBERS:
            raise ValueError("metadata inspection dimensions exceed the contract bound")
        if len(self.resources) > MAX_METADATA_MEMBERS:
            raise ValueError("metadata inspection resources exceed the contract bound")
        if len(self.tabular_sections) > MAX_TABULAR_SECTIONS:
            raise ValueError("metadata inspection tabular sections exceed the contract bound")
        if len(self.forms) > MAX_METADATA_FORMS:
            raise ValueError("metadata inspection forms exceed the contract bound")
        if len(self.modules) > MAX_METADATA_MODULES:
            raise ValueError("metadata inspection modules exceed the contract bound")
        if len(self.recorders) > MAX_METADATA_RECORDERS:
            raise ValueError("metadata inspection recorders exceed the contract bound")
        if self.omitted_member_count < 0:
            raise ValueError("omitted_member_count must be non-negative")
        for item in self.attributes:
            if item.kind is not MetadataMemberKind.ATTRIBUTE:
                raise ValueError("attributes collection contains a non-attribute member")
        for item in self.dimensions:
            if item.kind is not MetadataMemberKind.DIMENSION:
                raise ValueError("dimensions collection contains a non-dimension member")
        for item in self.resources:
            if item.kind is not MetadataMemberKind.RESOURCE:
                raise ValueError("resources collection contains a non-resource member")
        _require_unique_names(self.attributes, "attribute")
        _require_unique_names(self.dimensions, "dimension")
        _require_unique_names(self.resources, "resource")
        _require_unique_names(self.tabular_sections, "tabular section")
        _require_unique_modules(self.modules)
        object.__setattr__(self, "forms", _normalized_segments(self.forms, "form name"))
        object.__setattr__(self, "recorders", _normalized_strings(self.recorders, "recorder"))
        for field_name in ("periodicity", "write_mode", "register_type"):
            raw = getattr(self, field_name)
            if raw is not None:
                object.__setattr__(self, field_name, _bounded_value(raw, field_name))
        if (
            self.object_kind is MetadataObjectKind.COMMON_MODULE
            and self.common_module_execution is None
        ):
            raise ValueError("CommonModule inspection requires execution properties")
        if (
            self.object_kind is not MetadataObjectKind.COMMON_MODULE
            and self.common_module_execution is not None
        ):
            raise ValueError("common module execution properties belong only to CommonModule")
        form_names = {item.casefold() for item in self.forms}
        if any(
            item.owner is not None and item.owner.casefold() not in form_names
            for item in self.modules
        ):
            raise ValueError("form module owner must identify a normalized form")

    @property
    def truncated(self) -> bool:
        return self.omitted_member_count > 0 or any(
            section.omitted_attribute_count > 0 for section in self.tabular_sections
        )


class MetadataInspectionTools(Protocol):
    async def inspect_metadata(
        self,
        request: MetadataInspectionRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[MetadataInspection]: ...


class MetadataInspectionError(RuntimeError):
    def __init__(self, kind: MetadataInspectionFailureKind, message: str) -> None:
        bounded = message.strip()[:2048]
        if not bounded:
            raise ValueError("metadata inspection error message must not be empty")
        super().__init__(bounded)
        self.kind = kind
        self.message = bounded


def _segment(value: str, label: str) -> str:
    normalized = value.strip()
    if not normalized or any(char in normalized for char in ("/", "\\", ".")):
        raise ValueError(f"{label} must be one non-empty metadata segment")
    if len(normalized) > MAX_METADATA_NAME_CHARS:
        raise ValueError(f"{label} exceeds the contract bound")
    return normalized


def _bounded_value(value: str, label: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{label} must not be empty")
    if len(normalized) > MAX_METADATA_VALUE_CHARS:
        raise ValueError(f"{label} exceeds the contract bound")
    return normalized


def _normalized_segments(values: tuple[str, ...], label: str) -> tuple[str, ...]:
    normalized = tuple(_segment(item, label) for item in values)
    casefolded = tuple(item.casefold() for item in normalized)
    if len(casefolded) != len(set(casefolded)):
        raise ValueError(f"duplicate {label}s are not allowed")
    return normalized


def _normalized_strings(values: tuple[str, ...], label: str) -> tuple[str, ...]:
    normalized = tuple(_bounded_value(item, label) for item in values)
    casefolded = tuple(item.casefold() for item in normalized)
    if len(casefolded) != len(set(casefolded)):
        raise ValueError(f"duplicate {label}s are not allowed")
    return normalized


def _require_unique_names(values: tuple[object, ...], label: str) -> None:
    names = [getattr(item, "name", None) for item in values]
    if any(not isinstance(name, str) for name in names):
        raise ValueError(f"{label} entries must expose a name")
    normalized = [name.casefold() for name in names if isinstance(name, str)]
    if len(normalized) != len(set(normalized)):
        raise ValueError(f"duplicate {label} names are not allowed")


def _require_unique_modules(values: tuple[MetadataModule, ...]) -> None:
    identities = tuple(
        (item.name.casefold(), None if item.owner is None else item.owner.casefold())
        for item in values
    )
    if len(identities) != len(set(identities)):
        raise ValueError("duplicate module identities are not allowed")


def _sha256(value: str, label: str) -> str:
    digest = value.casefold()
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError(f"metadata inspection {label} must be SHA-256")
    return digest


__all__ = [
    "MAX_METADATA_FORMS",
    "MAX_METADATA_MEMBERS",
    "MAX_METADATA_MODULES",
    "MAX_METADATA_NAME_CHARS",
    "MAX_METADATA_RECORDERS",
    "MAX_METADATA_VALUE_CHARS",
    "MAX_SOURCE_REVISION_CHARS",
    "MAX_TABULAR_ATTRIBUTES",
    "MAX_TABULAR_SECTIONS",
    "MAX_TYPE_SUMMARY_CHARS",
    "CommonModuleExecution",
    "MetadataInspection",
    "MetadataInspectionError",
    "MetadataInspectionFailureKind",
    "MetadataInspectionProvenance",
    "MetadataInspectionRequest",
    "MetadataInspectionTools",
    "MetadataMember",
    "MetadataMemberKind",
    "MetadataModule",
    "MetadataObjectKind",
    "MetadataOwnership",
    "MetadataTabularSection",
]
