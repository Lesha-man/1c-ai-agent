from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from math import isfinite
from typing import Protocol

from tools.backends import ToolBackendIdentity
from tools.onec import (
    DEFAULT_CONTROLS,
    Diagnostic,
    MutationState,
    OperationControls,
    OperationStatus,
    Retryability,
    SourcePath,
)

_MAX_FAILURE_MESSAGE_CHARS = 4096
_MAX_EVENT_TEXT_CHARS = 4096
_SHA256 = re.compile(r"[0-9a-f]{64}")
_EVENT_NAME = re.compile(r"[A-Za-zА-Яа-яЁё0-9_.:-]{1,128}")
_MOMENT = re.compile(r"[0-5]\d:[0-5]\d\.\d{6}")
_FIELD_KEY = re.compile(r"[A-Za-zА-Яа-яЁё0-9_.:-]{1,128}")
_PROCESS_ID = re.compile(r"[A-Za-z0-9_.-]{1,256}")
_THREAD_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")

_MAX_FILES_HARD = 256
_MAX_DIRECTORY_ENTRIES_HARD = 100_000
_MAX_BYTES_HARD = 1024 * 1024 * 1024
_MAX_RECORDS_HARD = 200_000
_MAX_EVENTS_HARD = 10_000
_MAX_RECORD_BYTES_HARD = 8 * 1024 * 1024
_MAX_FIELDS_HARD = 1024
_MAX_OUTPUT_TEXT_HARD = 1024 * 1024
_MAX_UNKNOWN_FIELDS_HARD = 128
_MAX_CORRELATIONS_HARD = 64


class TechLogOperationName(StrEnum):
    ANALYZE = "analyze_technological_log"


class TechLogCategory(StrEnum):
    ERROR = "error"
    SLOW = "slow"
    WAIT = "wait"
    LOCK = "lock"
    DEADLOCK = "deadlock"
    DATABASE = "database"
    CALL = "call"
    OTHER = "other"


class TechLogFailureKind(StrEnum):
    INVALID_REQUEST = "invalid_request"
    SOURCE_VALIDATION = "source_validation"
    FORMAT = "format"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    INTERNAL = "internal"


@dataclass(frozen=True, slots=True)
class TechLogLimits:
    max_files: int = 32
    max_directory_entries: int = 4096
    max_bytes: int = 64 * 1024 * 1024
    max_records: int = 10_000
    max_events: int = 1000
    max_record_bytes: int = 1024 * 1024
    max_fields_per_record: int = 128
    max_output_text_chars: int = 16_384
    max_unknown_fields_per_event: int = 16
    max_correlations_per_event: int = 16

    def __post_init__(self) -> None:
        _bounded_positive(self.max_files, _MAX_FILES_HARD, "max_files")
        _bounded_positive(
            self.max_directory_entries,
            _MAX_DIRECTORY_ENTRIES_HARD,
            "max_directory_entries",
        )
        _bounded_positive(self.max_bytes, _MAX_BYTES_HARD, "max_bytes")
        _bounded_positive(self.max_records, _MAX_RECORDS_HARD, "max_records")
        _bounded_positive(self.max_events, _MAX_EVENTS_HARD, "max_events")
        _bounded_positive(self.max_record_bytes, _MAX_RECORD_BYTES_HARD, "max_record_bytes")
        _bounded_positive(self.max_fields_per_record, _MAX_FIELDS_HARD, "max_fields_per_record")
        _bounded_positive(
            self.max_output_text_chars,
            _MAX_OUTPUT_TEXT_HARD,
            "max_output_text_chars",
        )
        _bounded_positive(
            self.max_unknown_fields_per_event,
            _MAX_UNKNOWN_FIELDS_HARD,
            "max_unknown_fields_per_event",
        )
        _bounded_positive(
            self.max_correlations_per_event,
            _MAX_CORRELATIONS_HARD,
            "max_correlations_per_event",
        )


@dataclass(frozen=True, slots=True)
class TechLogFilter:
    categories: tuple[TechLogCategory, ...] = (
        TechLogCategory.ERROR,
        TechLogCategory.SLOW,
        TechLogCategory.WAIT,
        TechLogCategory.LOCK,
        TechLogCategory.DEADLOCK,
        TechLogCategory.DATABASE,
    )
    event_names: tuple[str, ...] = ()
    slow_threshold_ms: float = 1000.0

    def __post_init__(self) -> None:
        if not self.categories or any(
            not isinstance(item, TechLogCategory) for item in self.categories
        ):
            raise ValueError("tech-log filter requires typed categories")
        if len(self.categories) != len(set(self.categories)):
            raise ValueError("tech-log filter categories must be unique")
        normalized_names = tuple(item.strip().upper() for item in self.event_names)
        if any(_EVENT_NAME.fullmatch(item) is None for item in normalized_names):
            raise ValueError("tech-log event_names contain an invalid event identity")
        if len(normalized_names) != len(set(normalized_names)):
            raise ValueError("tech-log event_names must be unique")
        if not isfinite(self.slow_threshold_ms) or self.slow_threshold_ms < 0:
            raise ValueError("slow_threshold_ms must be finite and non-negative")
        object.__setattr__(self, "event_names", normalized_names)


@dataclass(frozen=True, slots=True)
class TechLogAnalysisRequest:
    source: SourcePath
    filter: TechLogFilter = field(default_factory=TechLogFilter)
    limits: TechLogLimits = field(default_factory=TechLogLimits)

    def __post_init__(self) -> None:
        if not isinstance(self.source, SourcePath):
            raise TypeError("tech-log source must be a SourcePath")
        if not isinstance(self.filter, TechLogFilter):
            raise TypeError("tech-log filter must be a TechLogFilter")
        if not isinstance(self.limits, TechLogLimits):
            raise TypeError("tech-log limits must be TechLogLimits")


@dataclass(frozen=True, slots=True)
class TechLogCorrelation:
    key: str
    value_sha256: str

    def __post_init__(self) -> None:
        key = self.key.strip().casefold()
        if not key or len(key) > 128 or any(character.isspace() for character in key):
            raise ValueError("tech-log correlation key is invalid")
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "value_sha256", _digest(self.value_sha256))


@dataclass(frozen=True, slots=True)
class TechLogEvent:
    source: SourcePath
    record_index: int
    moment: str
    duration_us: int
    duration_ms: float
    event_name: str
    level: int
    categories: tuple[TechLogCategory, ...]
    process: str | None = None
    os_thread: str | None = None
    correlations: tuple[TechLogCorrelation, ...] = ()
    correlation_ambiguous: bool = False
    correlations_truncated: bool = False
    correlation_incomplete: bool = False
    parse_incomplete: bool = False
    message_sha256: str | None = None
    message_excerpt: str | None = None
    sql_sha256: str | None = None
    sql_excerpt: str | None = None
    unknown_fields: tuple[str, ...] = ()
    unknown_fields_truncated: bool = False

    def __post_init__(self) -> None:
        if self.record_index < 1:
            raise ValueError("tech-log record_index must be positive")
        if _MOMENT.fullmatch(self.moment) is None:
            raise ValueError("tech-log moment is invalid")
        if self.duration_us < 0 or not isfinite(self.duration_ms) or self.duration_ms < 0:
            raise ValueError("tech-log duration must be non-negative")
        if not isinstance(self.level, int) or isinstance(self.level, bool) or self.level < 0:
            raise ValueError("tech-log level must be a non-negative integer")
        if _EVENT_NAME.fullmatch(self.event_name) is None:
            raise ValueError("tech-log event_name is invalid")
        if not self.categories or any(
            not isinstance(item, TechLogCategory) for item in self.categories
        ):
            raise ValueError("tech-log event requires typed categories")
        if len(self.categories) != len(set(self.categories)):
            raise ValueError("tech-log event categories must be unique")
        if len(self.correlations) != len({item.key for item in self.correlations}):
            raise ValueError("tech-log event correlations must have unique keys")
        for label, value, pattern in (
            ("process", self.process, _PROCESS_ID),
            ("os_thread", self.os_thread, _THREAD_ID),
        ):
            if value is not None and (
                not isinstance(value, str) or pattern.fullmatch(value) is None
            ):
                raise ValueError(f"tech-log {label} is not a safe normalized identity")
        for label, value in (
            ("message_excerpt", self.message_excerpt),
            ("sql_excerpt", self.sql_excerpt),
        ):
            if value is not None and (
                not isinstance(value, str) or "\x00" in value or len(value) > _MAX_EVENT_TEXT_CHARS
            ):
                raise ValueError(f"tech-log {label} exceeds the contract bound")
        for value in (self.message_sha256, self.sql_sha256):
            if value is not None:
                _digest(value)
        if any(_FIELD_KEY.fullmatch(item) is None for item in self.unknown_fields):
            raise ValueError("tech-log unknown field names are invalid")


@dataclass(frozen=True, slots=True)
class TechLogSourceFile:
    path: SourcePath
    size_bytes: int
    scanned_bytes: int
    scanned_sha256: str
    source_sha256: str | None
    complete: bool

    def __post_init__(self) -> None:
        if self.size_bytes < 0 or self.scanned_bytes < 0 or self.scanned_bytes > self.size_bytes:
            raise ValueError("tech-log source byte counters are invalid")
        object.__setattr__(self, "scanned_sha256", _digest(self.scanned_sha256))
        if self.source_sha256 is not None:
            object.__setattr__(self, "source_sha256", _digest(self.source_sha256))
        if self.complete and (self.scanned_bytes != self.size_bytes or self.source_sha256 is None):
            raise ValueError("complete tech-log source requires a full fingerprint")
        if not self.complete and self.source_sha256 is not None:
            raise ValueError("partial tech-log source cannot claim a full fingerprint")


@dataclass(frozen=True, slots=True)
class TechLogAnalysis:
    source: SourcePath
    files_discovered: int
    source_files: tuple[TechLogSourceFile, ...]
    events: tuple[TechLogEvent, ...]
    bytes_scanned: int
    records_scanned: int
    malformed_records: int
    correlations_ambiguous: int
    correlations_incomplete: int
    truncated: bool
    truncation_reasons: tuple[str, ...]

    def __post_init__(self) -> None:
        counters = (
            self.files_discovered,
            self.bytes_scanned,
            self.records_scanned,
            self.malformed_records,
            self.correlations_ambiguous,
            self.correlations_incomplete,
        )
        if any(value < 0 for value in counters):
            raise ValueError("tech-log analysis counters must be non-negative")
        if self.files_discovered < len(self.source_files):
            raise ValueError("files_discovered cannot be smaller than scanned file count")
        if not self.truncated and self.truncation_reasons:
            raise ValueError("non-truncated tech-log analysis cannot carry truncation reasons")
        if self.truncated and not self.truncation_reasons:
            raise ValueError("truncated tech-log analysis requires a reason")
        if len(self.truncation_reasons) != len(set(self.truncation_reasons)):
            raise ValueError("tech-log truncation reasons must be unique")


@dataclass(frozen=True, slots=True)
class TechLogFailure:
    kind: TechLogFailureKind
    message: str
    retryability: Retryability
    mutation_state: MutationState = MutationState.NOT_MUTATED

    def __post_init__(self) -> None:
        if (
            not isinstance(self.kind, TechLogFailureKind)
            or not self.message.strip()
            or len(self.message) > _MAX_FAILURE_MESSAGE_CHARS
        ):
            raise ValueError("tech-log failure is invalid or exceeds its contract bound")
        if self.mutation_state is not MutationState.NOT_MUTATED:
            raise ValueError("tech-log analysis is read-only and cannot report mutation")
        if (
            self.kind
            in {
                TechLogFailureKind.INVALID_REQUEST,
                TechLogFailureKind.SOURCE_VALIDATION,
                TechLogFailureKind.FORMAT,
                TechLogFailureKind.CANCELLED,
            }
            and self.retryability is not Retryability.NEVER
        ):
            raise ValueError("terminal tech-log failure must not be retryable")


@dataclass(frozen=True, slots=True)
class TechLogAnalysisResult:
    operation: TechLogOperationName
    status: OperationStatus
    duration_seconds: float
    request: TechLogAnalysisRequest
    backend_identity: ToolBackendIdentity
    parser_version: str
    analysis: TechLogAnalysis | None = None
    diagnostics: tuple[Diagnostic, ...] = ()
    failure: TechLogFailure | None = None

    def __post_init__(self) -> None:
        if self.operation is not TechLogOperationName.ANALYZE:
            raise ValueError("tech-log result operation is invalid")
        if not isfinite(self.duration_seconds) or self.duration_seconds < 0:
            raise ValueError("tech-log analysis duration must be finite and non-negative")
        if not self.parser_version.strip() or len(self.parser_version) > 128:
            raise ValueError("tech-log parser_version is invalid")
        if self.status is OperationStatus.SUCCEEDED:
            if self.analysis is None or self.failure is not None:
                raise ValueError("successful tech-log analysis requires value and no failure")
        else:
            if self.analysis is not None or self.failure is None:
                raise ValueError("failed tech-log analysis requires failure and no value")
            if self.status is OperationStatus.CANCELLED:
                if self.failure.kind is not TechLogFailureKind.CANCELLED:
                    raise ValueError("cancelled tech-log result requires CANCELLED failure")
            elif self.status is not OperationStatus.FAILED:
                raise ValueError("read-only tech-log analysis supports success/failed/cancelled")
        if len(self.diagnostics) > 32:
            raise ValueError("tech-log analysis carries too many diagnostics")

    @property
    def succeeded(self) -> bool:
        return self.status is OperationStatus.SUCCEEDED


class TechnologicalLogAnalyzer(Protocol):
    @property
    def backend_identity(self) -> ToolBackendIdentity: ...

    @property
    def parser_version(self) -> str: ...

    async def analyze(
        self,
        request: TechLogAnalysisRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> TechLogAnalysisResult: ...


def _bounded_positive(value: int, maximum: int, field: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= maximum:
        raise ValueError(f"{field} must be between 1 and {maximum}")


def _digest(value: str) -> str:
    digest = value.strip().casefold()
    if _SHA256.fullmatch(digest) is None:
        raise ValueError("tech-log digest must be lowercase SHA-256")
    return digest


__all__ = [
    "TechLogAnalysis",
    "TechLogAnalysisRequest",
    "TechLogAnalysisResult",
    "TechLogCategory",
    "TechLogCorrelation",
    "TechLogEvent",
    "TechLogFailure",
    "TechLogFailureKind",
    "TechLogFilter",
    "TechLogLimits",
    "TechLogOperationName",
    "TechLogSourceFile",
    "TechnologicalLogAnalyzer",
]
