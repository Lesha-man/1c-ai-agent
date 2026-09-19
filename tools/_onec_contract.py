from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from math import isfinite
from pathlib import PurePosixPath
from typing import Generic, Protocol, TypeVar

MAX_DIAGNOSTICS = 32
MAX_DIAGNOSTIC_CODE_CHARS = 128
MAX_DIAGNOSTIC_MESSAGE_CHARS = 2048
MAX_DIAGNOSTIC_RAW_CHARS = 8192
MAX_FAILURE_MESSAGE_CHARS = 4096
DEFAULT_OPERATION_TIMEOUT_SECONDS = 300.0


class CapabilityName(str, Enum):
    SEARCH_CODE = "search_code"
    READ_TEXT = "read_text"
    INSPECT_METADATA = "inspect_metadata"
    WRITE_TEXT = "write_text"
    DUMP_OBJECTS = "dump_objects"
    LOAD_CHANGES = "load_changes"
    CHECK_CONFIGURATION = "check_configuration"
    UPDATE_DATABASE = "update_database"
    RUN_TEST = "run_test"
    READ_ONLY_QUERY = "read_only_query"
    READ_EVENT_LOG = "read_event_log"


_VALUE_REQUIRED_CAPABILITIES = frozenset(
    {
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
        CapabilityName.INSPECT_METADATA,
        CapabilityName.DUMP_OBJECTS,
        CapabilityName.RUN_TEST,
        CapabilityName.READ_ONLY_QUERY,
        CapabilityName.READ_EVENT_LOG,
    }
)
_WINDOWS_RESERVED_BASENAMES = frozenset(
    {
        "AUX",
        "CLOCK$",
        "COM1",
        "COM2",
        "COM3",
        "COM4",
        "COM5",
        "COM6",
        "COM7",
        "COM8",
        "COM9",
        "COM¹",
        "COM²",
        "COM³",
        "CON",
        "CONIN$",
        "CONOUT$",
        "LPT1",
        "LPT2",
        "LPT3",
        "LPT4",
        "LPT5",
        "LPT6",
        "LPT7",
        "LPT8",
        "LPT9",
        "LPT¹",
        "LPT²",
        "LPT³",
        "NUL",
        "PRN",
    }
)
_WINDOWS_FORBIDDEN_PATH_CHARS = frozenset('<>:"|?*')


class OperationStatus(str, Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class FailureKind(str, Enum):
    INVALID_INPUT = "invalid_input"
    CAPABILITY_UNAVAILABLE = "capability_unavailable"
    PLATFORM_STARTUP = "platform_startup"
    TOOL_STARTUP = "tool_startup"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    LOCK_CONFLICT = "lock_conflict"
    SESSION_CONFLICT = "session_conflict"
    SOURCE_VALIDATION = "source_validation"
    DUMP = "dump"
    LOAD = "load"
    CONFIGURATION_CHECK = "configuration_check"
    DATABASE_UPDATE = "database_update"
    ACCEPTANCE_TEST = "acceptance_test"
    UNKNOWN_STATE = "unknown_state"
    INTERNAL = "internal"


_SPECIAL_STATUS_FAILURE_KIND = {
    OperationStatus.UNAVAILABLE: FailureKind.CAPABILITY_UNAVAILABLE,
    OperationStatus.CANCELLED: FailureKind.CANCELLED,
    OperationStatus.UNKNOWN: FailureKind.UNKNOWN_STATE,
}
_SPECIAL_FAILURE_KINDS = frozenset(_SPECIAL_STATUS_FAILURE_KIND.values())
_TERMINAL_FAILURE_KINDS = frozenset(
    {
        FailureKind.INVALID_INPUT,
        FailureKind.CAPABILITY_UNAVAILABLE,
        FailureKind.SOURCE_VALIDATION,
    }
)
_NON_RETRYABLE_FAILURE_KINDS = _TERMINAL_FAILURE_KINDS | frozenset(
    {
        FailureKind.CANCELLED,
        FailureKind.CONFIGURATION_CHECK,
        FailureKind.ACCEPTANCE_TEST,
    }
)
_STARTUP_FAILURE_KINDS = frozenset(
    {
        FailureKind.PLATFORM_STARTUP,
        FailureKind.TOOL_STARTUP,
    }
)
_DOMAIN_FAILURE_OPERATION = {
    FailureKind.DUMP: CapabilityName.DUMP_OBJECTS,
    FailureKind.LOAD: CapabilityName.LOAD_CHANGES,
    FailureKind.CONFIGURATION_CHECK: CapabilityName.CHECK_CONFIGURATION,
    FailureKind.DATABASE_UPDATE: CapabilityName.UPDATE_DATABASE,
    FailureKind.ACCEPTANCE_TEST: CapabilityName.RUN_TEST,
}


class Retryability(str, Enum):
    NEVER = "never"
    SAFE = "safe"
    AFTER_RECONCILIATION = "after_reconciliation"
    UNKNOWN = "unknown"


class MutationState(str, Enum):
    NOT_MUTATED = "not_mutated"
    MUTATED = "mutated"
    UNKNOWN = "unknown"


class ScopeKind(str, Enum):
    PARTIAL = "partial"
    FULL = "full"


class MutationEffect(str, Enum):
    READ_ONLY = "read_only"
    WORKSPACE = "workspace"
    INFOBASE = "infobase"
    WORKSPACE_AND_INFOBASE = "workspace_and_infobase"


_INTRINSIC_CAPABILITY_EFFECT = {
    CapabilityName.SEARCH_CODE: MutationEffect.READ_ONLY,
    CapabilityName.READ_TEXT: MutationEffect.READ_ONLY,
    CapabilityName.INSPECT_METADATA: MutationEffect.READ_ONLY,
    CapabilityName.WRITE_TEXT: MutationEffect.WORKSPACE,
    CapabilityName.DUMP_OBJECTS: MutationEffect.WORKSPACE,
    CapabilityName.LOAD_CHANGES: MutationEffect.INFOBASE,
    CapabilityName.CHECK_CONFIGURATION: MutationEffect.READ_ONLY,
    CapabilityName.UPDATE_DATABASE: MutationEffect.INFOBASE,
    CapabilityName.RUN_TEST: MutationEffect.INFOBASE,
    CapabilityName.READ_ONLY_QUERY: MutationEffect.READ_ONLY,
    CapabilityName.READ_EVENT_LOG: MutationEffect.READ_ONLY,
}
_READ_ONLY_CAPABILITIES = frozenset(
    name
    for name, effect in _INTRINSIC_CAPABILITY_EFFECT.items()
    if effect is MutationEffect.READ_ONLY
)


class ResourceKind(str, Enum):
    CONFIGURATION = "configuration"
    METADATA_OBJECT = "metadata_object"
    SOURCE_PATH = "source_path"
    TEST_SCENARIO = "test_scenario"


class EvidenceKind(str, Enum):
    LOG = "log"
    NATIVE_RESULT = "native_result"
    SOURCE_DUMP = "source_dump"
    DIFF = "diff"
    TEST_RESULT = "test_result"
    SCREENSHOT = "screenshot"
    OTHER = "other"


_LOAD_SUCCESS_EVIDENCE_KINDS = frozenset(
    {
        EvidenceKind.NATIVE_RESULT,
        EvidenceKind.SOURCE_DUMP,
    }
)
_CHECK_SUCCESS_EVIDENCE_KINDS = frozenset({EvidenceKind.NATIVE_RESULT})


def _normalize_sha256(value: str) -> str:
    digest = value.lower()
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError("sha256 must contain exactly 64 hexadecimal characters")
    return digest


def _is_invalid_windows_component(component: str) -> bool:
    if component.endswith((" ", ".")):
        return True
    if any(ord(char) < 32 or char in _WINDOWS_FORBIDDEN_PATH_CHARS for char in component):
        return True
    basename = component.split(".", 1)[0].upper()
    return basename in _WINDOWS_RESERVED_BASENAMES


@dataclass(frozen=True, slots=True)
class SourcePath:
    """Canonical portable repository/workspace-relative source path."""

    value: str

    def __post_init__(self) -> None:
        normalized = self.value.replace("\\", "/")
        path = PurePosixPath(normalized)
        if (
            not normalized
            or "\x00" in normalized
            or path.is_absolute()
            or str(path) == "."
            or ".." in path.parts
            or any(_is_invalid_windows_component(part) for part in path.parts)
        ):
            raise ValueError(f"source path must be a safe portable relative path: {self.value!r}")
        object.__setattr__(self, "value", path.as_posix())

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class ConfigurationTarget:
    """Semantic 1C metadata target independent of a concrete dump/load tool."""

    object_type: str
    name: str
    child_path: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object_type = self.object_type.strip()
        name = self.name.strip()
        child_path = tuple(segment.strip() for segment in self.child_path)
        for label, value in (("object_type", object_type), ("name", name)):
            if not value or "." in value or "/" in value or "\\" in value:
                raise ValueError(f"{label} must be one non-empty metadata segment")
        for segment in child_path:
            if not segment or "." in segment or "/" in segment or "\\" in segment:
                raise ValueError("child_path entries must be non-empty metadata segments")
        object.__setattr__(self, "object_type", object_type)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "child_path", child_path)

    @property
    def reference(self) -> str:
        return ".".join((self.object_type, self.name, *self.child_path))


@dataclass(frozen=True, slots=True)
class TestScenarioId:
    value: str

    def __post_init__(self) -> None:
        value = self.value.strip()
        if not value:
            raise ValueError("test scenario id must not be empty")
        object.__setattr__(self, "value", value)


@dataclass(frozen=True, slots=True)
class TestObservation:
    scenario: TestScenarioId
    passed: bool
    summary: str = ""


@dataclass(frozen=True, slots=True)
class ResourceRef:
    kind: ResourceKind
    identifier: str

    def __post_init__(self) -> None:
        if self.kind is ResourceKind.SOURCE_PATH:
            identifier = SourcePath(self.identifier).value
        elif self.kind is ResourceKind.METADATA_OBJECT:
            segments = self.identifier.split(".")
            if len(segments) < 2:
                raise ValueError("metadata resource identifier requires object type and name")
            identifier = ConfigurationTarget(
                object_type=segments[0],
                name=segments[1],
                child_path=tuple(segments[2:]),
            ).reference
        elif self.kind is ResourceKind.TEST_SCENARIO:
            identifier = TestScenarioId(self.identifier).value
        else:
            identifier = self.identifier.strip()
            if not identifier:
                raise ValueError("resource identifier must not be empty")
        object.__setattr__(self, "identifier", identifier)

    @classmethod
    def from_target(cls, target: ConfigurationTarget) -> ResourceRef:
        return cls(ResourceKind.METADATA_OBJECT, target.reference)

    @classmethod
    def from_source_path(cls, path: SourcePath) -> ResourceRef:
        return cls(ResourceKind.SOURCE_PATH, path.value)


@dataclass(frozen=True, slots=True)
class OperationScope:
    kind: ScopeKind
    resources: tuple[ResourceRef, ...] = ()

    def __post_init__(self) -> None:
        if self.kind is ScopeKind.PARTIAL and not self.resources:
            raise ValueError("partial scope requires at least one resource")
        if self.kind is ScopeKind.FULL and self.resources:
            raise ValueError("full scope must not enumerate partial resources")

    @classmethod
    def partial(cls, resources: Sequence[ResourceRef]) -> OperationScope:
        return cls(ScopeKind.PARTIAL, tuple(resources))

    @classmethod
    def full(cls) -> OperationScope:
        return cls(ScopeKind.FULL)


class CancellationToken(Protocol):
    @property
    def is_cancelled(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class OperationControls:
    timeout_seconds: float | None = DEFAULT_OPERATION_TIMEOUT_SECONDS
    deadline: datetime | None = None
    cancellation: CancellationToken | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if self.timeout_seconds is None and self.deadline is None:
            raise ValueError("operation controls require a timeout or deadline")
        if self.timeout_seconds is not None and (
            not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be finite and positive")
        if self.deadline is not None and (
            self.deadline.tzinfo is None or self.deadline.utcoffset() is None
        ):
            raise ValueError("deadline must have a defined UTC offset")


DEFAULT_CONTROLS = OperationControls()


@dataclass(frozen=True, slots=True)
class Diagnostic:
    code: str
    message: str
    raw_excerpt: str = ""
    truncated: bool = False

    def __post_init__(self) -> None:
        if not self.code.strip():
            raise ValueError("diagnostic code must not be empty")
        if len(self.code) > MAX_DIAGNOSTIC_CODE_CHARS:
            raise ValueError("diagnostic code exceeds the contract bound")
        if len(self.message) > MAX_DIAGNOSTIC_MESSAGE_CHARS:
            raise ValueError("diagnostic message exceeds the contract bound")
        if len(self.raw_excerpt) > MAX_DIAGNOSTIC_RAW_CHARS:
            raise ValueError("raw diagnostic excerpt exceeds the contract bound")

    @classmethod
    def bounded(cls, code: str, message: str, raw: str = "") -> Diagnostic:
        bounded_code = code[:MAX_DIAGNOSTIC_CODE_CHARS]
        bounded_message = message[:MAX_DIAGNOSTIC_MESSAGE_CHARS]
        bounded_raw = raw[:MAX_DIAGNOSTIC_RAW_CHARS]
        return cls(
            code=bounded_code,
            message=bounded_message,
            raw_excerpt=bounded_raw,
            truncated=(
                len(code) > len(bounded_code)
                or len(message) > len(bounded_message)
                or len(raw) > len(bounded_raw)
            ),
        )


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    evidence_id: str
    kind: EvidenceKind
    location: str
    sha256: str | None = None
    media_type: str | None = None

    def __post_init__(self) -> None:
        if not self.evidence_id.strip():
            raise ValueError("evidence_id must not be empty")
        if not self.location.strip():
            raise ValueError("evidence location must not be empty")
        if self.sha256 is not None:
            object.__setattr__(self, "sha256", _normalize_sha256(self.sha256))


@dataclass(frozen=True, slots=True)
class OperationFailure:
    kind: FailureKind
    message: str
    retryability: Retryability
    mutation_state: MutationState = MutationState.NOT_MUTATED

    def __post_init__(self) -> None:
        if not self.message.strip():
            raise ValueError("failure message must not be empty")
        if len(self.message) > MAX_FAILURE_MESSAGE_CHARS:
            raise ValueError("failure message exceeds the contract bound")
        if (
            self.kind in _NON_RETRYABLE_FAILURE_KINDS
            and self.retryability is not Retryability.NEVER
        ):
            raise ValueError(f"{self.kind.value} failure must use Retryability.NEVER")
        if (
            self.kind in _TERMINAL_FAILURE_KINDS
            and self.mutation_state is not MutationState.NOT_MUTATED
        ):
            raise ValueError(f"{self.kind.value} failure must be non-mutating")
        if (
            self.kind in _STARTUP_FAILURE_KINDS
            and self.mutation_state is not MutationState.NOT_MUTATED
        ):
            raise ValueError(f"{self.kind.value} failure must be non-mutating")
        if (
            self.kind is FailureKind.UNKNOWN_STATE
            and self.mutation_state is not MutationState.UNKNOWN
        ):
            raise ValueError("UNKNOWN_STATE failure requires unknown mutation state")
        if (
            self.mutation_state is MutationState.UNKNOWN
            and self.kind is not FailureKind.UNKNOWN_STATE
        ):
            raise ValueError("unknown mutation state requires UNKNOWN_STATE failure kind")
        if self.mutation_state is MutationState.UNKNOWN and self.retryability is Retryability.SAFE:
            raise ValueError(
                "unknown mutation state cannot be safely retried before reconciliation"
            )


T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class OperationResult(Generic[T]):
    operation: CapabilityName
    status: OperationStatus
    duration_seconds: float
    scope: OperationScope
    value: T | None = None
    affected_resources: tuple[ResourceRef, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()
    failure: OperationFailure | None = None

    def __post_init__(self) -> None:
        if not isfinite(self.duration_seconds) or self.duration_seconds < 0:
            raise ValueError("duration_seconds must be finite and non-negative")
        if len(self.diagnostics) > MAX_DIAGNOSTICS:
            raise ValueError("too many diagnostics for one operation result")
        if self.status is OperationStatus.SUCCEEDED and self.failure is not None:
            raise ValueError("successful result cannot carry a failure")
        if (
            self.status is OperationStatus.SUCCEEDED
            and self.operation in _VALUE_REQUIRED_CAPABILITIES
            and self.value is None
        ):
            raise ValueError(f"successful {self.operation.value} result requires a value")
        if (
            self.status is OperationStatus.SUCCEEDED
            and self.operation is CapabilityName.RUN_TEST
            and (not isinstance(self.value, TestObservation) or not self.value.passed)
        ):
            raise ValueError("successful run_test result requires a passed TestObservation")
        if (
            self.status is OperationStatus.SUCCEEDED
            and self.operation is CapabilityName.LOAD_CHANGES
            and not any(item.kind in _LOAD_SUCCESS_EVIDENCE_KINDS for item in self.evidence)
        ):
            raise ValueError(
                "successful load_changes requires native-result or source-verification evidence"
            )
        if (
            self.status is OperationStatus.SUCCEEDED
            and self.operation is CapabilityName.CHECK_CONFIGURATION
            and not any(item.kind in _CHECK_SUCCESS_EVIDENCE_KINDS for item in self.evidence)
        ):
            raise ValueError(
                "successful check_configuration requires authoritative native-result evidence"
            )
        if self.status is not OperationStatus.SUCCEEDED and self.failure is None:
            raise ValueError("non-success result must carry a structured failure")
        if self.status is not OperationStatus.SUCCEEDED and self.value is not None:
            raise ValueError("non-success result cannot carry a success value")
        if self.failure is not None:
            expected_kind = _SPECIAL_STATUS_FAILURE_KIND.get(self.status)
            if expected_kind is not None and self.failure.kind is not expected_kind:
                raise ValueError(
                    f"{self.status.value} status requires {expected_kind.value} failure kind"
                )
            if (
                self.status is OperationStatus.FAILED
                and self.failure.kind in _SPECIAL_FAILURE_KINDS
            ):
                raise ValueError(
                    f"{self.failure.kind.value} failure kind requires its dedicated operation status"
                )
            expected_operation = _DOMAIN_FAILURE_OPERATION.get(self.failure.kind)
            if expected_operation is not None and self.operation is not expected_operation:
                raise ValueError(
                    f"{self.failure.kind.value} failure kind requires "
                    f"{expected_operation.value} operation"
                )
            if (
                self.operation in _READ_ONLY_CAPABILITIES
                and self.failure.mutation_state is not MutationState.NOT_MUTATED
            ):
                raise ValueError(
                    f"{self.operation.value} is read-only and cannot report mutated/unknown state"
                )
        if (
            self.failure is not None
            and self.failure.mutation_state is MutationState.UNKNOWN
            and self.status is not OperationStatus.UNKNOWN
        ):
            raise ValueError("unknown mutation state requires UNKNOWN operation status")
        if self.status is OperationStatus.UNKNOWN and (
            self.failure is None or self.failure.mutation_state is not MutationState.UNKNOWN
        ):
            raise ValueError("unknown result requires unknown mutation state")

    @property
    def succeeded(self) -> bool:
        return self.status is OperationStatus.SUCCEEDED


@dataclass(frozen=True, slots=True)
class Capability:
    name: CapabilityName
    available: bool
    mutation_effect: MutationEffect
    supports_partial: bool
    requires_baseline: bool
    supports_cancellation: bool
    limitations: tuple[str, ...] = ()
    unavailable_reason: str | None = None

    def __post_init__(self) -> None:
        if self.available and self.unavailable_reason is not None:
            raise ValueError("available capability cannot have unavailable_reason")
        if not self.available and not (self.unavailable_reason or "").strip():
            raise ValueError("unavailable capability requires a reason")
        expected_effect = _INTRINSIC_CAPABILITY_EFFECT.get(self.name)
        if expected_effect is not None and self.mutation_effect is not expected_effect:
            raise ValueError(
                f"{self.name.value} requires intrinsic mutation effect {expected_effect.value}"
            )
        if self.mutation_effect is MutationEffect.READ_ONLY and self.requires_baseline:
            raise ValueError("read-only capability cannot require a mutation baseline")


@dataclass(frozen=True, slots=True)
class CapabilityManifest:
    capabilities: tuple[Capability, ...]

    def __post_init__(self) -> None:
        names = [capability.name for capability in self.capabilities]
        if len(names) != len(set(names)):
            raise ValueError("capability manifest contains duplicate capability names")

    def get(self, name: CapabilityName) -> Capability | None:
        return next((item for item in self.capabilities if item.name is name), None)

    def require(self, name: CapabilityName) -> Capability:
        capability = self.get(name)
        if capability is None or not capability.available:
            reason = capability.unavailable_reason if capability else "not declared"
            raise CapabilityUnavailableError(name, reason or "unavailable")
        return capability


class CapabilityUnavailableError(RuntimeError):
    def __init__(self, capability: CapabilityName, reason: str) -> None:
        super().__init__(f"capability {capability.value!r} is unavailable: {reason}")
        self.capability = capability
        self.reason = reason


@dataclass(frozen=True, slots=True)
class SearchMatch:
    path: SourcePath
    excerpt: str
    line: int | None = None

    def __post_init__(self) -> None:
        if self.line is not None and self.line < 1:
            raise ValueError("search match line must be positive")


@dataclass(frozen=True, slots=True)
class TextSnapshot:
    path: SourcePath
    content: str
    sha256: str | None = None

    def __post_init__(self) -> None:
        if self.sha256 is not None:
            object.__setattr__(self, "sha256", _normalize_sha256(self.sha256))


class OneCTools(Protocol):
    """Stable semantic 1C capabilities exposed to the product-agent layer."""

    def capabilities(self) -> CapabilityManifest: ...

    async def search_code(
        self, query: str, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[tuple[SearchMatch, ...]]: ...

    async def read_text(
        self, path: SourcePath, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[TextSnapshot]: ...

    async def write_text(
        self,
        path: SourcePath,
        content: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]: ...

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]: ...

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]: ...

    async def check_configuration(
        self, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[None]: ...

    async def update_database(
        self, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[None]: ...

    async def run_test(
        self,
        scenario: TestScenarioId,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TestObservation]: ...
