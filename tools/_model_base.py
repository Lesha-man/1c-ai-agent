from __future__ import annotations

from enum import StrEnum

MODEL_GATEWAY_SCHEMA_VERSION = 1
MAX_IDENTIFIER_CHARS = 128
MAX_DESCRIPTION_CHARS = 2048
MAX_FAILURE_MESSAGE_CHARS = 4096
MAX_PROVIDER_REQUEST_ID_CHARS = 512
MAX_JSON_DEPTH = 12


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


def _require_identifier(value: str, field_name: str) -> None:
    _require_text(value, field_name, MAX_IDENTIFIER_CHARS)
    if any(char.isspace() for char in value):
        raise ValueError(f"{field_name} must not contain whitespace")


def _require_text(value: str, field_name: str, max_chars: int) -> None:
    if not value or value.isspace():
        raise ValueError(f"{field_name} must not be empty")
    if len(value) > max_chars:
        raise ValueError(f"{field_name} exceeds the contract bound")
