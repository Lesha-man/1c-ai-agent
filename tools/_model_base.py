from __future__ import annotations

from enum import Enum, StrEnum
from math import isfinite
from typing import TypeVar

MODEL_GATEWAY_SCHEMA_VERSION = 1
MAX_IDENTIFIER_CHARS = 128
MAX_DESCRIPTION_CHARS = 2048
MAX_FAILURE_MESSAGE_CHARS = 4096
MAX_PROVIDER_REQUEST_ID_CHARS = 512
MAX_JSON_DEPTH = 12
MAX_MODEL_JSON_CHARS = 262_144
MAX_SCHEMA_PROPERTIES = 256
MAX_SCHEMA_ENUM_VALUES = 256

EnumT = TypeVar("EnumT", bound=Enum)


class ModelFailureKind(StrEnum):
    CONFIGURATION = "configuration"
    AUTHENTICATION = "authentication"
    RATE_LIMIT = "rate-limit"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    MALFORMED_OUTPUT = "malformed-output"
    CONTEXT_LIMIT = "context-limit"
    REFUSAL = "refusal"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class ModelRetryability(StrEnum):
    NEVER = "never"
    SAFE = "safe"
    AFTER_DELAY = "after-delay"
    UNKNOWN = "unknown"


_DEFAULT_RETRYABILITY = {
    ModelFailureKind.CONFIGURATION: ModelRetryability.NEVER,
    ModelFailureKind.AUTHENTICATION: ModelRetryability.NEVER,
    ModelFailureKind.RATE_LIMIT: ModelRetryability.AFTER_DELAY,
    ModelFailureKind.TIMEOUT: ModelRetryability.SAFE,
    ModelFailureKind.UNAVAILABLE: ModelRetryability.SAFE,
    ModelFailureKind.MALFORMED_OUTPUT: ModelRetryability.NEVER,
    ModelFailureKind.CONTEXT_LIMIT: ModelRetryability.NEVER,
    ModelFailureKind.REFUSAL: ModelRetryability.NEVER,
    ModelFailureKind.CANCELLED: ModelRetryability.NEVER,
    ModelFailureKind.UNKNOWN: ModelRetryability.UNKNOWN,
}


class ModelContractError(ValueError):
    def __init__(self, kind: ModelFailureKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def _require_enum(value: object, enum_type: type[EnumT], field_name: str) -> EnumT:
    if not isinstance(value, enum_type):
        raise TypeError(f"{field_name} must be a {enum_type.__name__}")
    return value


def _require_identifier(value: object, field_name: str) -> str:
    text = _require_text(value, field_name, MAX_IDENTIFIER_CHARS)
    if any(char.isspace() for char in text):
        raise ValueError(f"{field_name} must not contain whitespace")
    return text


def _require_text(value: object, field_name: str, max_chars: int) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    if not value or value.isspace():
        raise ValueError(f"{field_name} must not be empty")
    if len(value) > max_chars:
        raise ValueError(f"{field_name} exceeds the contract bound")
    return value


def _require_positive_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer")
    if value <= 0:
        raise ValueError(f"{field_name} must be positive")
    return value


def _require_non_negative_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer")
    if value < 0:
        raise ValueError(f"{field_name} must be non-negative")
    return value


def _require_finite_number(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field_name} must be a number")
    numeric = float(value)
    if not isfinite(numeric):
        raise ValueError(f"{field_name} must be finite")
    return numeric


def _require_positive_number(value: object, field_name: str) -> float:
    numeric = _require_finite_number(value, field_name)
    if numeric <= 0:
        raise ValueError(f"{field_name} must be finite and positive")
    return numeric


def _require_non_negative_number(value: object, field_name: str) -> float:
    numeric = _require_finite_number(value, field_name)
    if numeric < 0:
        raise ValueError(f"{field_name} must be finite and non-negative")
    return numeric
