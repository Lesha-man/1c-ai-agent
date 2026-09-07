from __future__ import annotations

from datetime import datetime
from enum import StrEnum

TASK_STATE_SCHEMA_VERSION = 1
MAX_TOOL_DIAGNOSTIC_CHARS = 2048
MAX_FAILURE_DIAGNOSIS_CHARS = 4096
MAX_TASK_FAILURE_SUMMARY_CHARS = 2048
MAX_EVIDENCE_SUMMARY_CHARS = 2048


class TaskStateError(ValueError):
    """Task state is malformed or violates a lifecycle invariant."""


class TaskStatus(StrEnum):
    CREATED = "created"
    DISCOVERING = "discovering"
    PLANNING = "planning"
    EXECUTING = "executing"
    VERIFYING = "verifying"
    RETRYING = "retrying"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    NEEDS_HUMAN = "needs-human"
    UNSUPPORTED = "unsupported"


class CriterionResult(StrEnum):
    UNKNOWN = "unknown"
    PASSED = "passed"
    FAILED = "failed"
    BLOCKED = "blocked"
    UNSUPPORTED = "unsupported"


class VerificationKind(StrEnum):
    SOURCE = "source"
    STATIC = "static"
    DESIGNER = "designer"
    DATABASE = "database"
    ENTERPRISE = "enterprise"
    CUSTOM = "custom"


class EvidenceKind(StrEnum):
    IMPLEMENTATION = "implementation"
    ACCEPTANCE = "acceptance"


class AttemptStatus(StrEnum):
    IN_PROGRESS = "in-progress"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class ToolOutcomeStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class MutationState(StrEnum):
    NOT_APPLICABLE = "not-applicable"
    NOT_RUN = "not-run"
    KNOWN_SUCCEEDED = "known-succeeded"
    KNOWN_FAILED = "known-failed"
    UNKNOWN = "unknown"


class BlockerKind(StrEnum):
    UNSUPPORTED_CAPABILITY = "unsupported-capability"
    MISSING_PREREQUISITE = "missing-prerequisite"
    AMBIGUOUS_REQUIREMENT = "ambiguous-requirement"
    EXTERNAL_DEPENDENCY = "external-dependency"
    REPEATED_FAILURE = "repeated-failure"
    RESOURCE_LIMIT = "resource-limit"
    SAFETY_BOUNDARY = "safety-boundary"


class TaskFailureKind(StrEnum):
    INVALID_INPUT = "invalid-input"
    CONFIGURATION = "configuration"
    DISCOVERY = "discovery"
    PLANNING = "planning"
    EXECUTION = "execution"
    VERIFICATION = "verification"
    PERSISTENCE = "persistence"
    INTERNAL = "internal"


_BLOCKING_STATUSES = {
    TaskStatus.BLOCKED,
    TaskStatus.NEEDS_HUMAN,
    TaskStatus.UNSUPPORTED,
}
_TERMINAL_STATUSES = {
    TaskStatus.COMPLETED,
    TaskStatus.FAILED,
    TaskStatus.CANCELLED,
    TaskStatus.UNSUPPORTED,
}
_ALLOWED_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.CREATED: frozenset(
        {
            TaskStatus.DISCOVERING,
            TaskStatus.PLANNING,
            TaskStatus.FAILED,
            TaskStatus.BLOCKED,
            TaskStatus.CANCELLED,
            TaskStatus.NEEDS_HUMAN,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.DISCOVERING: frozenset(
        {
            TaskStatus.PLANNING,
            TaskStatus.FAILED,
            TaskStatus.BLOCKED,
            TaskStatus.CANCELLED,
            TaskStatus.NEEDS_HUMAN,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.PLANNING: frozenset(
        {
            TaskStatus.DISCOVERING,
            TaskStatus.EXECUTING,
            TaskStatus.FAILED,
            TaskStatus.BLOCKED,
            TaskStatus.CANCELLED,
            TaskStatus.NEEDS_HUMAN,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.EXECUTING: frozenset(
        {
            TaskStatus.VERIFYING,
            TaskStatus.FAILED,
            TaskStatus.BLOCKED,
            TaskStatus.CANCELLED,
            TaskStatus.NEEDS_HUMAN,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.VERIFYING: frozenset(
        {
            TaskStatus.COMPLETED,
            TaskStatus.RETRYING,
            TaskStatus.FAILED,
            TaskStatus.BLOCKED,
            TaskStatus.CANCELLED,
            TaskStatus.NEEDS_HUMAN,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.RETRYING: frozenset(
        {
            TaskStatus.DISCOVERING,
            TaskStatus.PLANNING,
            TaskStatus.EXECUTING,
            TaskStatus.FAILED,
            TaskStatus.BLOCKED,
            TaskStatus.CANCELLED,
            TaskStatus.NEEDS_HUMAN,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.BLOCKED: frozenset(
        {
            TaskStatus.DISCOVERING,
            TaskStatus.PLANNING,
            TaskStatus.EXECUTING,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
            TaskStatus.NEEDS_HUMAN,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.NEEDS_HUMAN: frozenset(
        {
            TaskStatus.DISCOVERING,
            TaskStatus.PLANNING,
            TaskStatus.FAILED,
            TaskStatus.BLOCKED,
            TaskStatus.CANCELLED,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.COMPLETED: frozenset(),
    TaskStatus.FAILED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
    TaskStatus.UNSUPPORTED: frozenset(),
}


def _require_text(value: str, field_name: str, max_chars: int | None = None) -> None:
    if not value or value.isspace():
        raise TaskStateError(f"{field_name} must be a non-empty string")
    if max_chars is not None and len(value) > max_chars:
        raise TaskStateError(f"{field_name} exceeds the persisted-state bound")


def _validate_timestamp(value: str, field_name: str) -> datetime:
    _require_text(value, field_name)
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise TaskStateError(f"{field_name} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise TaskStateError(f"{field_name} must include a timezone")
    return parsed


def _require_unique(values: tuple[str, ...], field_name: str) -> None:
    if len(set(values)) != len(values):
        raise TaskStateError(f"{field_name} must not contain duplicates")
    for value in values:
        _require_text(value, field_name)
