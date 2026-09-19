from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from math import isfinite
from typing import Protocol

from tools.backends import BackendTrust, ToolBackendIdentity
from tools.onec import (
    DEFAULT_CONTROLS,
    Capability,
    CapabilityManifest,
    CapabilityName,
    MutationEffect,
    OperationControls,
    OperationResult,
)

_IDENTIFIER = re.compile(r"[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]{0,127}")
_EVENT_NAME = re.compile(r"[A-Za-zА-Яа-яЁё0-9_.$:-]{1,256}")
_SHA256 = re.compile(r"[0-9a-f]{64}")

_MAX_QUERY_CHARS_HARD = 32_768
_MAX_PARAMETERS_HARD = 64
_MIN_PARAMETER_INTEGER_HARD = -(1 << 63)
_MAX_PARAMETER_INTEGER_HARD = (1 << 63) - 1
_MAX_ROWS_HARD = 10_000
_MAX_COLUMNS_HARD = 256
_MAX_QUERY_CELLS_HARD = 16_384
_MAX_CELL_CHARS_HARD = 16_384
_MAX_RESULT_TEXT_CHARS_HARD = 2 * 1024 * 1024
_MAX_FILTER_VALUES_HARD = 128
_MAX_EVENT_RECORDS_HARD = 1_000
_MAX_EVENT_TEXT_CHARS_HARD = 16_384
_MAX_EVENT_TOTAL_TEXT_HARD = 2 * 1024 * 1024

_FORBIDDEN_QUERY_TOKENS = frozenset(
    {
        "ПОМЕСТИТЬ",
        "УНИЧТОЖИТЬ",
        "УДАЛИТЬ",
        "ОБНОВИТЬ",
        "ВСТАВИТЬ",
        "СОЗДАТЬ",
        "ИЗМЕНИТЬ",
        "ВЫПОЛНИТЬ",
        "INTO",
        "DROP",
        "DELETE",
        "UPDATE",
        "INSERT",
        "CREATE",
        "ALTER",
        "EXEC",
        "EXECUTE",
    }
)


class QueryValueKind(StrEnum):
    NULL = "null"
    BOOLEAN = "boolean"
    INTEGER = "integer"
    NUMBER = "number"
    DATETIME = "datetime"
    STRING = "string"
    VALUE = "value"


@dataclass(frozen=True, slots=True)
class QueryLimits:
    max_query_chars: int = 8192
    max_parameters: int = 16
    max_rows: int = 100
    max_columns: int = 64
    max_cell_chars: int = 4096
    max_result_text_chars: int = 64 * 1024

    def __post_init__(self) -> None:
        _bounded_positive(self.max_query_chars, _MAX_QUERY_CHARS_HARD, "max_query_chars")
        _bounded_positive(self.max_parameters, _MAX_PARAMETERS_HARD, "max_parameters")
        _bounded_positive(self.max_rows, _MAX_ROWS_HARD, "max_rows")
        _bounded_positive(self.max_columns, _MAX_COLUMNS_HARD, "max_columns")
        if self.max_rows * self.max_columns > _MAX_QUERY_CELLS_HARD:
            raise ValueError("query row/column bounds exceed the hard structural cell budget")
        _bounded_positive(self.max_cell_chars, _MAX_CELL_CHARS_HARD, "max_cell_chars")
        _bounded_positive(
            self.max_result_text_chars,
            _MAX_RESULT_TEXT_CHARS_HARD,
            "max_result_text_chars",
        )


QueryParameterScalar = str | int | float | bool | None


@dataclass(frozen=True, slots=True)
class QueryParameter:
    name: str
    value: QueryParameterScalar

    def __post_init__(self) -> None:
        name = self.name.strip()
        if _IDENTIFIER.fullmatch(name) is None:
            raise ValueError("query parameter name must be one bounded 1C identifier")
        value = self.value
        if isinstance(value, str):
            if "\x00" in value or len(value) > _MAX_CELL_CHARS_HARD:
                raise ValueError("query string parameter exceeds the contract bound")
        elif isinstance(value, int) and not isinstance(value, bool):
            if not _MIN_PARAMETER_INTEGER_HARD <= value <= _MAX_PARAMETER_INTEGER_HARD:
                raise ValueError("query integer parameter exceeds the signed 64-bit contract bound")
        elif isinstance(value, float) and not isfinite(value):
            raise ValueError("query numeric parameter must be finite")
        elif value is not None and not isinstance(value, (bool, int, float)):
            raise TypeError("query parameters support only bounded scalar values")
        object.__setattr__(self, "name", name)


@dataclass(frozen=True, slots=True)
class ReadOnlyQueryRequest:
    text: str
    parameters: tuple[QueryParameter, ...] = ()
    limits: QueryLimits = field(default_factory=QueryLimits)

    def __post_init__(self) -> None:
        if not isinstance(self.limits, QueryLimits):
            raise TypeError("query limits must be QueryLimits")
        text = validate_read_only_query(self.text, max_chars=self.limits.max_query_chars)
        if not isinstance(self.parameters, tuple) or any(
            not isinstance(item, QueryParameter) for item in self.parameters
        ):
            raise TypeError("query parameters must be QueryParameter values")
        if len(self.parameters) > self.limits.max_parameters:
            raise ValueError("query parameter count exceeds the request bound")
        names = tuple(item.name.casefold() for item in self.parameters)
        if len(names) != len(set(names)):
            raise ValueError("query parameter names must be unique case-insensitively")
        references = {
            item.casefold()
            for item in re.findall(
                r"&([A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]{0,127})",
                _query_code_without_strings(text),
            )
        }
        if references != set(names):
            raise ValueError("query parameter references must exactly match supplied parameters")
        object.__setattr__(self, "text", text)


@dataclass(frozen=True, slots=True)
class QueryColumn:
    name: str

    def __post_init__(self) -> None:
        name = self.name.strip()
        if not name or "\x00" in name or len(name) > 256:
            raise ValueError("query column name exceeds the contract bound")
        object.__setattr__(self, "name", name)


@dataclass(frozen=True, slots=True)
class QueryCell:
    kind: QueryValueKind
    text: str = ""
    truncated: bool = False
    full_sha256: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, QueryValueKind):
            raise TypeError("query cell kind must be QueryValueKind")
        if "\x00" in self.text or len(self.text) > _MAX_CELL_CHARS_HARD:
            raise ValueError("query cell text exceeds the contract bound")
        if not isinstance(self.truncated, bool):
            raise TypeError("query cell truncated must be boolean")
        if self.kind is QueryValueKind.NULL and self.text:
            raise ValueError("null query cell cannot contain text")
        if self.truncated and self.full_sha256 is None:
            raise ValueError("truncated query cell requires full value fingerprint")
        if not self.truncated and self.full_sha256 is not None:
            raise ValueError("complete query cell cannot claim truncation fingerprint")
        if self.full_sha256 is not None:
            object.__setattr__(self, "full_sha256", _digest(self.full_sha256))


@dataclass(frozen=True, slots=True)
class QueryRow:
    cells: tuple[QueryCell, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.cells, tuple) or any(
            not isinstance(item, QueryCell) for item in self.cells
        ):
            raise TypeError("query row cells must be QueryCell values")
        if len(self.cells) > _MAX_COLUMNS_HARD:
            raise ValueError("query row exceeds hard column bound")


@dataclass(frozen=True, slots=True)
class ReadOnlyQueryResult:
    backend: ToolBackendIdentity
    columns: tuple[QueryColumn, ...]
    rows: tuple[QueryRow, ...]
    truncated: bool = False
    truncation_reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.backend, ToolBackendIdentity):
            raise TypeError("query result backend must be ToolBackendIdentity")
        if not self.columns or len(self.columns) > _MAX_COLUMNS_HARD:
            raise ValueError("query result requires bounded columns")
        if len(self.rows) > _MAX_ROWS_HARD:
            raise ValueError("query result exceeds hard row bound")
        if any(len(row.cells) != len(self.columns) for row in self.rows):
            raise ValueError("query row width must match query columns")
        _validate_truncation(self.truncated, self.truncation_reasons)


class EventLogLevel(StrEnum):
    ERROR = "error"
    WARNING = "warning"
    INFORMATION = "information"
    NOTE = "note"


class EventLogTransactionStatus(StrEnum):
    COMMITTED = "committed"
    ROLLED_BACK = "rolled_back"
    NOT_FINISHED = "not_finished"
    NO_TRANSACTION = "no_transaction"


@dataclass(frozen=True, slots=True)
class EventLogFilter:
    start: datetime
    end: datetime | None = None
    levels: tuple[EventLogLevel, ...] = ()
    transaction_statuses: tuple[EventLogTransactionStatus, ...] = ()
    event_names: tuple[str, ...] = ()
    application_names: tuple[str, ...] = ()
    session: str | None = None
    metadata_names: tuple[str, ...] = ()
    data_references: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _aware(self.start, "event-log start")
        if self.end is not None:
            _aware(self.end, "event-log end")
            if self.end < self.start:
                raise ValueError("event-log end must not precede start")
        _typed_unique(self.levels, EventLogLevel, "event-log levels")
        _typed_unique(
            self.transaction_statuses,
            EventLogTransactionStatus,
            "event-log transaction statuses",
        )
        object.__setattr__(
            self,
            "event_names",
            _bounded_filter_values(self.event_names, "event names", event_identity=True),
        )
        object.__setattr__(
            self,
            "application_names",
            _bounded_filter_values(self.application_names, "application names"),
        )
        if self.session is not None:
            session = self.session.strip()
            if not session or "\x00" in session or len(session) > 256:
                raise ValueError("event-log session filter exceeds the contract bound")
            object.__setattr__(self, "session", session)
        object.__setattr__(
            self,
            "metadata_names",
            _bounded_filter_values(self.metadata_names, "metadata names"),
        )
        object.__setattr__(
            self,
            "data_references",
            _bounded_filter_values(self.data_references, "data references"),
        )


@dataclass(frozen=True, slots=True)
class EventLogLimits:
    max_records: int = 100
    max_text_chars: int = 4096
    max_total_text_chars: int = 64 * 1024

    def __post_init__(self) -> None:
        _bounded_positive(self.max_records, _MAX_EVENT_RECORDS_HARD, "max_records")
        _bounded_positive(self.max_text_chars, _MAX_EVENT_TEXT_CHARS_HARD, "max_text_chars")
        _bounded_positive(
            self.max_total_text_chars,
            _MAX_EVENT_TOTAL_TEXT_HARD,
            "max_total_text_chars",
        )


@dataclass(frozen=True, slots=True)
class EventLogRequest:
    filter: EventLogFilter
    limits: EventLogLimits = field(default_factory=EventLogLimits)

    def __post_init__(self) -> None:
        if not isinstance(self.filter, EventLogFilter):
            raise TypeError("event-log filter must be EventLogFilter")
        if not isinstance(self.limits, EventLogLimits):
            raise TypeError("event-log limits must be EventLogLimits")


@dataclass(frozen=True, slots=True)
class EventLogRecord:
    moment: datetime
    level: EventLogLevel | None
    event_name: str
    application_name: str = ""
    user: str = ""
    session: str = ""
    transaction_status: EventLogTransactionStatus | None = None
    metadata: str = ""
    comment: str = ""
    data: str = ""
    text_truncated: bool = False

    def __post_init__(self) -> None:
        _aware(self.moment, "event-log record moment")
        if self.level is not None and not isinstance(self.level, EventLogLevel):
            raise TypeError("event-log record level is invalid")
        if self.transaction_status is not None and not isinstance(
            self.transaction_status,
            EventLogTransactionStatus,
        ):
            raise TypeError("event-log transaction status is invalid")
        if _EVENT_NAME.fullmatch(self.event_name) is None:
            raise ValueError("event-log record event name is invalid")
        for label, value in (
            ("application", self.application_name),
            ("user", self.user),
            ("session", self.session),
            ("metadata", self.metadata),
            ("comment", self.comment),
            ("data", self.data),
        ):
            if "\x00" in value or len(value) > _MAX_EVENT_TEXT_CHARS_HARD:
                raise ValueError(f"event-log {label} exceeds the contract bound")
        if not isinstance(self.text_truncated, bool):
            raise TypeError("event-log text_truncated must be boolean")


@dataclass(frozen=True, slots=True)
class EventLogResult:
    backend: ToolBackendIdentity
    records: tuple[EventLogRecord, ...]
    truncated: bool = False
    truncation_reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.backend, ToolBackendIdentity):
            raise TypeError("event-log result backend must be ToolBackendIdentity")
        if len(self.records) > _MAX_EVENT_RECORDS_HARD:
            raise ValueError("event-log result exceeds hard record bound")
        _validate_truncation(self.truncated, self.truncation_reasons)


class OneCRuntimeDiagnostics(Protocol):
    @property
    def backend_identity(self) -> ToolBackendIdentity: ...

    def capabilities(self) -> CapabilityManifest: ...

    async def read_only_query(
        self,
        request: ReadOnlyQueryRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[ReadOnlyQueryResult]: ...

    async def read_event_log(
        self,
        request: EventLogRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[EventLogResult]: ...


def runtime_diagnostic_capabilities() -> CapabilityManifest:
    return CapabilityManifest(
        (
            Capability(
                CapabilityName.READ_ONLY_QUERY,
                True,
                MutationEffect.READ_ONLY,
                False,
                False,
                True,
                limitations=(
                    "validated single SELECT-style 1C query only",
                    "bounded scalar parameters/results",
                ),
            ),
            Capability(
                CapabilityName.READ_EVENT_LOG,
                True,
                MutationEffect.READ_ONLY,
                False,
                False,
                True,
                limitations=("bounded semantic event-log filters/results",),
            ),
        )
    )


def read_only_query_request_from_arguments(
    arguments: Mapping[str, object],
) -> ReadOnlyQueryRequest:
    if set(arguments) != {"text"}:
        raise ValueError("query arguments require exactly one text field")
    text = arguments["text"]
    if not isinstance(text, str):
        raise TypeError("query text argument must be a string")
    return ReadOnlyQueryRequest(text)


def event_log_request_from_arguments(
    arguments: Mapping[str, object],
) -> EventLogRequest:
    allowed = {
        "start",
        "end",
        "levels",
        "transaction_statuses",
        "event_names",
        "application_names",
        "session",
        "metadata_names",
        "data_references",
        "max_records",
    }
    if "start" not in arguments or not set(arguments).issubset(allowed):
        raise ValueError("event-log arguments require start and supported semantic filters only")
    start = _parse_aware_datetime(arguments["start"], "event-log start")
    end_raw = arguments.get("end")
    end = None if end_raw is None else _parse_aware_datetime(end_raw, "event-log end")
    levels = tuple(
        EventLogLevel(item)
        for item in _string_sequence(arguments.get("levels", ()), "event-log levels")
    )
    statuses = tuple(
        EventLogTransactionStatus(item)
        for item in _string_sequence(
            arguments.get("transaction_statuses", ()),
            "event-log transaction statuses",
        )
    )
    events = _string_sequence(arguments.get("event_names", ()), "event names")
    applications = _string_sequence(
        arguments.get("application_names", ()),
        "application names",
    )
    metadata_names = _string_sequence(
        arguments.get("metadata_names", ()),
        "metadata names",
    )
    data_references = _string_sequence(
        arguments.get("data_references", ()),
        "data references",
    )
    session = arguments.get("session")
    if session is not None and not isinstance(session, str):
        raise TypeError("event-log session must be a string")
    max_records = arguments.get("max_records", EventLogLimits().max_records)
    if isinstance(max_records, bool) or not isinstance(max_records, int):
        raise TypeError("event-log max_records must be an integer")
    return EventLogRequest(
        EventLogFilter(
            start,
            end,
            levels=levels,
            transaction_statuses=statuses,
            event_names=events,
            application_names=applications,
            session=session,
            metadata_names=metadata_names,
            data_references=data_references,
        ),
        EventLogLimits(max_records=max_records),
    )


def validate_read_only_query(text: str, *, max_chars: int = 8192) -> str:
    if not isinstance(text, str):
        raise TypeError("query text must be a string")
    normalized = text.strip()
    if not normalized or "\x00" in normalized or len(normalized) > max_chars:
        raise ValueError("query text is empty or outside its bound")
    code = _query_code_without_strings(normalized)
    if any(marker in code for marker in (";", "//", "--", "/*", "*/")):
        raise ValueError("query comments/batches are not allowed")
    collapsed = " ".join(code.upper().split())
    tokens = re.findall(r"[A-ZА-ЯЁ_]+", collapsed)
    if not tokens or tokens[0] not in {"SELECT", "ВЫБРАТЬ"}:
        raise ValueError("query must be one SELECT-style expression")
    if any(token in _FORBIDDEN_QUERY_TOKENS for token in tokens):
        raise ValueError("query contains unsupported mutating/temporary-table semantics")
    if "FOR UPDATE" in collapsed or "ДЛЯ ИЗМЕНЕНИЯ" in collapsed:
        raise ValueError("query locking semantics are not allowed")
    return normalized


def _parse_aware_datetime(value: object, field_name: str) -> datetime:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be an ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be ISO-8601") from exc
    _aware(parsed, field_name)
    return parsed


def _string_sequence(value: object, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, (tuple, list)) or any(not isinstance(item, str) for item in value):
        raise TypeError(f"{field_name} must be an array of strings")
    return tuple(value)


def _query_code_without_strings(text: str) -> str:
    output: list[str] = []
    in_string = False
    index = 0
    while index < len(text):
        char = text[index]
        if char == '"':
            if in_string and index + 1 < len(text) and text[index + 1] == '"':
                output.extend((" ", " "))
                index += 2
                continue
            in_string = not in_string
            output.append(" ")
        else:
            output.append(" " if in_string else char)
        index += 1
    if in_string:
        raise ValueError("query contains an unterminated string literal")
    return "".join(output)


def _bounded_filter_values(
    values: tuple[str, ...],
    field_name: str,
    *,
    event_identity: bool = False,
) -> tuple[str, ...]:
    if not isinstance(values, tuple) or len(values) > _MAX_FILTER_VALUES_HARD:
        raise ValueError(f"{field_name} exceed the contract bound")
    normalized = tuple(value.strip() for value in values)
    if any(
        not value
        or "\x00" in value
        or len(value) > 256
        or (event_identity and _EVENT_NAME.fullmatch(value) is None)
        for value in normalized
    ):
        raise ValueError(f"{field_name} contain an invalid value")
    folded = tuple(value.casefold() for value in normalized)
    if len(folded) != len(set(folded)):
        raise ValueError(f"{field_name} must be unique case-insensitively")
    return normalized


def _typed_unique(values: tuple[object, ...], expected: type[object], field_name: str) -> None:
    if not isinstance(values, tuple) or len(values) > _MAX_FILTER_VALUES_HARD:
        raise ValueError(f"{field_name} exceed the contract bound")
    if any(not isinstance(item, expected) for item in values):
        raise TypeError(f"{field_name} contain an invalid value")
    if len(values) != len(set(values)):
        raise ValueError(f"{field_name} must be unique")


def _aware(value: datetime, field_name: str) -> None:
    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must have a defined UTC offset")


def _validate_truncation(truncated: bool, reasons: tuple[str, ...]) -> None:
    if not isinstance(truncated, bool):
        raise TypeError("truncated must be boolean")
    if truncated != bool(reasons):
        raise ValueError("truncation flag and reasons disagree")
    if len(reasons) != len(set(reasons)):
        raise ValueError("truncation reasons must be unique")
    if any(not item or len(item) > 128 or any(char.isspace() for char in item) for item in reasons):
        raise ValueError("truncation reason is invalid")


def _bounded_positive(value: int, maximum: int, field_name: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= maximum:
        raise ValueError(f"{field_name} must be between 1 and {maximum}")


def _digest(value: str) -> str:
    digest = value.strip().casefold()
    if _SHA256.fullmatch(digest) is None:
        raise ValueError("fingerprint must be lowercase SHA-256")
    return digest


def fingerprint_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def repository_runtime_diagnostics_identity(revision: str) -> ToolBackendIdentity:
    return ToolBackendIdentity(
        "official-com-diagnostics",
        "1C:Enterprise COMConnector",
        revision,
        "integrations.onec_runtime_diagnostics.PowerShellComRuntimeDiagnostics",
        BackendTrust.OFFICIAL,
    )


__all__ = [
    "EventLogFilter",
    "EventLogLevel",
    "EventLogLimits",
    "EventLogRecord",
    "EventLogRequest",
    "EventLogResult",
    "EventLogTransactionStatus",
    "OneCRuntimeDiagnostics",
    "QueryCell",
    "QueryColumn",
    "QueryLimits",
    "QueryParameter",
    "QueryRow",
    "QueryValueKind",
    "ReadOnlyQueryRequest",
    "ReadOnlyQueryResult",
    "event_log_request_from_arguments",
    "fingerprint_text",
    "read_only_query_request_from_arguments",
    "repository_runtime_diagnostics_identity",
    "runtime_diagnostic_capabilities",
    "validate_read_only_query",
]
