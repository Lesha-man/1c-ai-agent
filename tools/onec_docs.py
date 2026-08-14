from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

DOCS_SCHEMA_VERSION = 1
_MAX_QUERY_CHARS = 512
_MAX_LOCATOR_CHARS = 2048
_MAX_MESSAGE_CHARS = 2048
_MAX_TITLE_CHARS = 512
_MAX_SECTION_CHARS = 512
_MAX_SNIPPET_BYTES = 256 * 1024
_MAX_TIMESTAMP_CHARS = 128


class DocumentationSource(StrEnum):
    ITS = "its.1c.ru"
    ONEC_DN = "1c-dn.com"


class DocumentationStatus(StrEnum):
    SUCCEEDED = "succeeded"
    NO_RESULT = "no-result"
    VERSION_UNAVAILABLE = "version-unavailable"
    SOURCE_UNAVAILABLE = "source-unavailable"
    ACCESS_REQUIRED = "access-required"
    TIMEOUT = "timeout"
    NETWORK_FAILURE = "network-failure"
    MALFORMED = "malformed"
    VERSION_AMBIGUOUS = "version-ambiguous"
    UNSUPPORTED_SOURCE = "unsupported-source"


@dataclass(frozen=True, slots=True)
class DocumentationBudget:
    result_limit: int = 5
    max_context_bytes: int = 16 * 1024
    max_response_bytes: int = 512 * 1024
    timeout_seconds: float = 10.0
    max_redirects: int = 3
    max_concurrency: int = 4

    def __post_init__(self) -> None:
        if not 1 <= self.result_limit <= 20:
            raise ValueError("documentation result_limit must be between 1 and 20")
        if not 512 <= self.max_context_bytes <= 256 * 1024:
            raise ValueError("documentation context budget is outside the supported range")
        if not 4 * 1024 <= self.max_response_bytes <= 2 * 1024 * 1024:
            raise ValueError("documentation response budget is outside the supported range")
        if not 0 < self.timeout_seconds <= 60:
            raise ValueError("documentation timeout must be between 0 and 60 seconds")
        if not 0 <= self.max_redirects <= 5:
            raise ValueError("documentation redirects must be between 0 and 5")
        if not 1 <= self.max_concurrency <= 8:
            raise ValueError("documentation concurrency must be between 1 and 8")


@dataclass(frozen=True, slots=True)
class DocumentationSourcePolicy:
    sources: tuple[DocumentationSource, ...] = (
        DocumentationSource.ITS,
        DocumentationSource.ONEC_DN,
    )

    def __post_init__(self) -> None:
        if not self.sources:
            raise ValueError("documentation source policy must contain at least one source")
        if len(self.sources) != len(set(self.sources)):
            raise ValueError("documentation source policy contains duplicates")


@dataclass(frozen=True, slots=True)
class DocumentationSearchRequest:
    query: str
    requested_version: str
    source_policy: DocumentationSourcePolicy = field(default_factory=DocumentationSourcePolicy)
    budget: DocumentationBudget = field(default_factory=DocumentationBudget)
    schema_version: int = DOCS_SCHEMA_VERSION

    def __post_init__(self) -> None:
        query = self.query.strip()
        version = normalize_platform_version(self.requested_version)
        if self.schema_version != DOCS_SCHEMA_VERSION:
            raise ValueError("unsupported documentation request schema version")
        if not query or len(query) > _MAX_QUERY_CHARS:
            raise ValueError("documentation query must be non-empty and bounded")
        object.__setattr__(self, "query", query)
        object.__setattr__(self, "requested_version", version)


@dataclass(frozen=True, slots=True)
class DocumentationReadRequest:
    locator: str
    requested_version: str
    source_policy: DocumentationSourcePolicy = field(default_factory=DocumentationSourcePolicy)
    budget: DocumentationBudget = field(default_factory=DocumentationBudget)
    schema_version: int = DOCS_SCHEMA_VERSION

    def __post_init__(self) -> None:
        locator = self.locator.strip()
        version = normalize_platform_version(self.requested_version)
        if self.schema_version != DOCS_SCHEMA_VERSION:
            raise ValueError("unsupported documentation request schema version")
        if not locator or len(locator) > _MAX_LOCATOR_CHARS:
            raise ValueError("documentation locator must be non-empty and bounded")
        object.__setattr__(self, "locator", locator)
        object.__setattr__(self, "requested_version", version)


@dataclass(frozen=True, slots=True)
class DocumentationSnippet:
    title: str
    section: str
    text: str
    canonical_locator: str
    source: DocumentationSource
    requested_version: str
    resolved_version: str
    retrieved_at: str
    content_sha256: str
    truncated: bool = False

    def __post_init__(self) -> None:
        if not all(
            value.strip()
            for value in (
                self.title,
                self.section,
                self.text,
                self.canonical_locator,
                self.retrieved_at,
            )
        ):
            raise ValueError("documentation snippet requires title/section/text/provenance")
        if len(self.title) > _MAX_TITLE_CHARS or len(self.section) > _MAX_SECTION_CHARS:
            raise ValueError("documentation title/section exceeds the contract bound")
        if len(self.canonical_locator) > _MAX_LOCATOR_CHARS:
            raise ValueError("documentation canonical locator exceeds the contract bound")
        if len(self.retrieved_at) > _MAX_TIMESTAMP_CHARS:
            raise ValueError("documentation retrieval timestamp exceeds the contract bound")
        if len(self.text.encode("utf-8")) > _MAX_SNIPPET_BYTES:
            raise ValueError("documentation snippet text exceeds the contract bound")
        requested = normalize_platform_version(self.requested_version)
        resolved = normalize_platform_version(self.resolved_version)
        if requested != resolved:
            raise ValueError(
                "accepted documentation snippet must match the requested platform version"
            )
        digest = self.content_sha256.lower()
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("documentation content_sha256 must be a SHA-256 digest")
        object.__setattr__(self, "requested_version", requested)
        object.__setattr__(self, "resolved_version", resolved)
        object.__setattr__(self, "content_sha256", digest)


@dataclass(frozen=True, slots=True)
class DocumentationResult:
    status: DocumentationStatus
    requested_version: str
    snippets: tuple[DocumentationSnippet, ...] = ()
    message: str = ""

    def __post_init__(self) -> None:
        version = normalize_platform_version(self.requested_version)
        message = self.message.strip()[:_MAX_MESSAGE_CHARS]
        if self.status is DocumentationStatus.SUCCEEDED and not self.snippets:
            raise ValueError("successful documentation result requires snippets")
        if self.status is not DocumentationStatus.SUCCEEDED and self.snippets:
            raise ValueError("failed documentation result cannot contain accepted snippets")
        if any(item.requested_version != version for item in self.snippets):
            raise ValueError("documentation result mixes requested platform versions")
        object.__setattr__(self, "requested_version", version)
        object.__setattr__(self, "message", message)


class OfficialDocumentationProvider(Protocol):
    async def search(self, request: DocumentationSearchRequest) -> DocumentationResult: ...

    async def read(self, request: DocumentationReadRequest) -> DocumentationResult: ...


def normalize_platform_version(value: str) -> str:
    parts = value.strip().split(".")
    if len(parts) != 3 or any(not part.isdigit() for part in parts):
        raise ValueError("platform version must have numeric major.minor.patch form")
    return ".".join(str(int(part)) for part in parts)


__all__ = [
    "DOCS_SCHEMA_VERSION",
    "DocumentationBudget",
    "DocumentationReadRequest",
    "DocumentationResult",
    "DocumentationSearchRequest",
    "DocumentationSnippet",
    "DocumentationSource",
    "DocumentationSourcePolicy",
    "DocumentationStatus",
    "OfficialDocumentationProvider",
    "normalize_platform_version",
]
