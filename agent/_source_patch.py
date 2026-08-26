from __future__ import annotations

import hashlib
from dataclasses import dataclass

from tools.model import JsonProperty, JsonSchema, JsonType
from tools.onec import SourcePath

from ._executor_types import SourceEdit

MAX_SOURCE_PATCHES = 12
MAX_PATCH_OPERATIONS = 12
MAX_OLD_FRAGMENT_CHARS = 4_096
MAX_REPLACEMENT_CHARS = 8_192
MAX_PATCH_TEXT_CHARS = 32_768
_PATCH_KEYS = frozenset({"path", "expected_sha256", "operations"})
_OPERATION_KEYS = frozenset({"old_fragment", "replacement"})


class SourcePatchError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class SourcePatchOperation:
    old_fragment: str
    replacement: str

    def __post_init__(self) -> None:
        if len(self.old_fragment) > MAX_OLD_FRAGMENT_CHARS:
            raise SourcePatchError("source patch old_fragment exceeds the bounded operation limit")
        if len(self.replacement) > MAX_REPLACEMENT_CHARS:
            raise SourcePatchError("source patch replacement exceeds the bounded operation limit")
        if self.old_fragment == self.replacement:
            raise SourcePatchError("source patch operation is a no-op")
        for label, value in (
            ("old_fragment", self.old_fragment),
            ("replacement", self.replacement),
        ):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise SourcePatchError(f"source patch {label} must be UTF-8 encodable") from exc


@dataclass(frozen=True, slots=True)
class SourcePatch:
    path: SourcePath
    expected_sha256: str
    operations: tuple[SourcePatchOperation, ...]

    def __post_init__(self) -> None:
        digest = self.expected_sha256.lower()
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise SourcePatchError("source patch expected_sha256 must be a SHA-256 hex digest")
        if not self.path.value.casefold().endswith(".bsl"):
            raise SourcePatchError("source patch accepts only existing BSL source paths")
        if not self.operations:
            raise SourcePatchError("source patch requires at least one operation")
        if len(self.operations) > MAX_PATCH_OPERATIONS:
            raise SourcePatchError("source patch exceeds the operation count bound")
        signatures = tuple((item.old_fragment, item.replacement) for item in self.operations)
        if len(signatures) != len(set(signatures)):
            raise SourcePatchError("source patch contains duplicate operations")
        patch_chars = sum(
            len(item.old_fragment) + len(item.replacement) for item in self.operations
        )
        if patch_chars > MAX_PATCH_TEXT_CHARS:
            raise SourcePatchError("source patch exceeds the total patch text bound")
        object.__setattr__(self, "expected_sha256", digest)


def parse_source_patch(value: object) -> SourcePatch:
    if not isinstance(value, dict):
        raise TypeError("source patch must be an object")
    if set(value) != _PATCH_KEYS:
        raise SourcePatchError("source patch contains unexpected or missing fields")
    path = value["path"]
    expected_sha256 = value["expected_sha256"]
    operations_value = value["operations"]
    if not isinstance(path, str):
        raise TypeError("source patch path must be a string")
    if not isinstance(expected_sha256, str):
        raise TypeError("source patch expected_sha256 must be a string")
    if not isinstance(operations_value, list):
        raise TypeError("source patch operations must be an array")
    operations: list[SourcePatchOperation] = []
    for item in operations_value:
        if not isinstance(item, dict):
            raise TypeError("source patch operation must be an object")
        if set(item) != _OPERATION_KEYS:
            raise SourcePatchError("source patch operation contains unexpected or missing fields")
        old_fragment = item["old_fragment"]
        replacement = item["replacement"]
        if not isinstance(old_fragment, str) or not isinstance(replacement, str):
            raise TypeError("source patch old_fragment/replacement must be strings")
        operations.append(SourcePatchOperation(old_fragment, replacement))
    return SourcePatch(SourcePath(path), expected_sha256, tuple(operations))


def materialize_source_patch(
    patch: SourcePatch,
    *,
    current_sha256: str,
    current_content: str,
) -> SourceEdit:
    current_digest = current_sha256.lower()
    try:
        current_bytes = current_content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise SourcePatchError("current source snapshot must be UTF-8 encodable") from exc
    actual_digest = hashlib.sha256(current_bytes).hexdigest()
    if current_digest != actual_digest:
        raise SourcePatchError("current source snapshot hash does not match its content")
    if patch.expected_sha256 != current_digest:
        raise SourcePatchError("source patch expected_sha256 is stale or fabricated")

    resolved: list[tuple[int, int, SourcePatchOperation]] = []
    for operation in patch.operations:
        if not operation.old_fragment:
            if current_content or len(patch.operations) != 1:
                raise SourcePatchError(
                    "empty source patch anchor is allowed only for one operation on an empty source"
                )
            resolved.append((0, 0, operation))
            continue
        start = current_content.find(operation.old_fragment)
        if start < 0:
            raise SourcePatchError("source patch old_fragment is missing from the current source")
        if current_content.find(operation.old_fragment, start + 1) >= 0:
            raise SourcePatchError("source patch old_fragment is ambiguous in the current source")
        end = start + len(operation.old_fragment)
        resolved.append((start, end, operation))

    resolved.sort(key=lambda item: item[0])
    previous_end = -1
    for start, end, _operation in resolved:
        if start < previous_end:
            raise SourcePatchError("source patch operations overlap in the current source")
        previous_end = end

    candidate = current_content
    for start, end, operation in reversed(resolved):
        candidate = candidate[:start] + operation.replacement + candidate[end:]
    if hashlib.sha256(candidate.encode("utf-8")).hexdigest() == actual_digest:
        raise SourcePatchError("source patch materializes to a byte no-op")
    return SourceEdit(patch.path, patch.expected_sha256, candidate)


def source_patch_schema() -> JsonSchema:
    operation = JsonSchema(
        JsonType.OBJECT,
        properties=(
            JsonProperty(
                "old_fragment",
                JsonSchema(JsonType.STRING, max_length=MAX_OLD_FRAGMENT_CHARS),
            ),
            JsonProperty(
                "replacement",
                JsonSchema(JsonType.STRING, max_length=MAX_REPLACEMENT_CHARS),
            ),
        ),
    )
    return JsonSchema(
        JsonType.OBJECT,
        properties=(
            JsonProperty("path", JsonSchema(JsonType.STRING, max_length=1024)),
            JsonProperty("expected_sha256", JsonSchema(JsonType.STRING, max_length=64)),
            JsonProperty(
                "operations",
                JsonSchema(
                    JsonType.ARRAY,
                    items=operation,
                    max_items=MAX_PATCH_OPERATIONS,
                ),
            ),
        ),
    )


__all__ = [
    "MAX_OLD_FRAGMENT_CHARS",
    "MAX_PATCH_OPERATIONS",
    "MAX_PATCH_TEXT_CHARS",
    "MAX_REPLACEMENT_CHARS",
    "MAX_SOURCE_PATCHES",
    "SourcePatch",
    "SourcePatchError",
    "SourcePatchOperation",
    "materialize_source_patch",
    "parse_source_patch",
    "source_patch_schema",
]
