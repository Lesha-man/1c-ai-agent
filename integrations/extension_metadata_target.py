from __future__ import annotations

import hashlib
import json
import os
import stat
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from tools.metadata import MetadataOperationName, metadata_root_source_path
from tools.onec import ConfigurationTarget
from tools.workspace import WorkspacePath

from . import _workspace_atomic as atomic
from ._workspace_safe_io import read_source_anchored
from .effective_configuration import ExistingExtensionInput
from .extension_metadata_policy import (
    ExtensionMetadataPolicyError,
    assess_extension_metadata_representation,
)

_MAX_SOURCE_BYTES = 8 * 1024 * 1024
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_SUPPORTED_OPERATIONS = frozenset(
    {
        MetadataOperationName.ADD_ATTRIBUTE,
        MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE,
    }
)


@dataclass(frozen=True, slots=True)
class ExtensionMetadataTargetBinding:
    """Durable pre-mutation identity for one extension-routed metadata operation."""

    operation: MetadataOperationName
    target: ConfigurationTarget
    source_path: WorkspacePath
    base_source_sha256: str
    base_object_uuid: str

    def __post_init__(self) -> None:
        if self.operation not in _SUPPORTED_OPERATIONS:
            raise ValueError("extension metadata target binding has an unsupported operation")
        if self.target.child_path:
            raise ValueError("extension metadata target binding requires a top-level target")
        expected = metadata_root_source_path(self.target)
        if self.source_path != expected:
            raise ValueError("extension metadata target binding source path does not match target")
        if len(self.base_source_sha256) != 64 or any(
            char not in "0123456789abcdef" for char in self.base_source_sha256
        ):
            raise ValueError("base_source_sha256 must be a lowercase SHA-256")
        object.__setattr__(
            self,
            "base_object_uuid",
            _canonical_uuid(self.base_object_uuid, "base object UUID"),
        )

    @property
    def identity_sha256(self) -> str:
        payload = {
            "operation": self.operation.value,
            "target": {
                "object_type": self.target.object_type,
                "name": self.target.name,
                "child_path": list(self.target.child_path),
            },
            "source_path": self.source_path.value,
            "base_source_sha256": self.base_source_sha256,
            "base_object_uuid": self.base_object_uuid,
        }
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def to_dict(self) -> dict[str, object]:
        return {
            "operation": self.operation.value,
            "target": {
                "object_type": self.target.object_type,
                "name": self.target.name,
                "child_path": list(self.target.child_path),
            },
            "source_path": self.source_path.value,
            "base_source_sha256": self.base_source_sha256,
            "base_object_uuid": self.base_object_uuid,
            "identity_sha256": self.identity_sha256,
        }


@dataclass(frozen=True, slots=True)
class ExtensionMetadataTargetAssessment:
    supported: bool
    reason: str
    binding: ExtensionMetadataTargetBinding | None = None
    direct_fallback_safe: bool = True

    def __post_init__(self) -> None:
        if not self.reason.strip():
            raise ValueError("extension metadata target assessment reason is required")
        if self.supported != (self.binding is not None):
            raise ValueError("supported target assessment requires exactly one binding")
        if self.supported and not self.direct_fallback_safe:
            raise ValueError("supported target assessment cannot forbid direct fallback")


def assess_extension_metadata_target(
    base_root: Path,
    extension_root: Path,
    operation: MetadataOperationName,
    target: ConfigurationTarget,
    *,
    preexisting_extensions: tuple[ExistingExtensionInput, ...] = (),
) -> ExtensionMetadataTargetAssessment:
    """Prove stable extension eligibility without requiring adopted-object creation yet.

    The durable identity intentionally contains only immutable logical-base evidence and the
    typed semantic operation. A concrete task-extension UUID does not exist until cfe-borrow
    materializes the adopted object inside the execution attempt, so it must never be part of
    the pre-mutation policy fingerprint.
    """

    if operation not in _SUPPORTED_OPERATIONS:
        return _unsupported(f"metadata operation is not extension-certified: {operation.value}")
    if target.child_path or target.object_type not in {"Catalog", "Document"}:
        return _unsupported(
            f"metadata target is not extension-certified: {target.reference}",
        )

    representation_missing = False
    try:
        concrete = assess_extension_metadata_representation(
            base_root,
            extension_root,
            target,
            preexisting_extensions=preexisting_extensions,
        )
    except ExtensionMetadataPolicyError as exc:
        if not exc.representation_missing:
            return _unsupported(str(exc), direct_fallback_safe=exc.direct_fallback_safe)
        representation_missing = True
        concrete = None

    if (
        representation_missing
        and operation is MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE
    ):
        return _unsupported(
            "tabular-section metadata editing requires an already-adopted task-extension object; "
            "top-level cfe-borrow materialization does not certify adopted child sections"
        )

    try:
        base_source, base_uuid = _base_identity(base_root, target)
    except (OSError, ValueError, atomic.AnchoredPathError) as exc:
        return _unsupported(
            f"logical base metadata identity is unavailable or unsafe: {exc}",
            direct_fallback_safe=False,
        )

    base_sha = hashlib.sha256(base_source).hexdigest()
    if concrete is not None and (
        concrete.base_source_sha256 != base_sha or concrete.base_object_uuid != base_uuid
    ):
        return _unsupported(
            "adopted representation disagrees with independently re-attested logical base",
            direct_fallback_safe=False,
        )

    binding = ExtensionMetadataTargetBinding(
        operation,
        target,
        metadata_root_source_path(target),
        base_sha,
        base_uuid,
    )
    state = "will be materialized during execution" if representation_missing else "already exists"
    return ExtensionMetadataTargetAssessment(
        True,
        f"typed metadata target is repository-certified for task-extension routing; adopted representation {state}",
        binding,
    )


def assert_materialized_target_binding(
    target_binding: ExtensionMetadataTargetBinding,
    *,
    base_source_sha256: str,
    base_object_uuid: str,
) -> None:
    """Bind post-cfe-borrow evidence back to the immutable pre-mutation target identity."""

    if base_source_sha256 != target_binding.base_source_sha256:
        raise ExtensionMetadataPolicyError(
            "logical base metadata changed after extension target selection"
        )
    if (
        _canonical_uuid(base_object_uuid, "materialized base object UUID")
        != target_binding.base_object_uuid
    ):
        raise ExtensionMetadataPolicyError(
            "materialized adopted object maps to a different logical base UUID"
        )


def _base_identity(
    base_root: Path,
    target: ConfigurationTarget,
) -> tuple[bytes, str]:
    root = _real_root(base_root)
    identity = atomic.capture_root_identity(root)
    path = metadata_root_source_path(target)
    raw = read_source_anchored(root, identity, tuple(path.value.split("/")))
    if len(raw) > _MAX_SOURCE_BYTES:
        raise ValueError("logical base metadata exceeds the bounded policy byte limit")
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("logical base metadata contains prohibited DTD/entity declarations")
    try:
        document = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError(f"logical base metadata is not valid XML: {exc}") from None
    objects = [item for item in list(document) if _local_name(item.tag) == target.object_type]
    if len(objects) != 1:
        raise ValueError(
            f"logical base metadata must contain exactly one {target.object_type} object"
        )
    metadata_object = objects[0]
    properties = _child(metadata_object, "Properties")
    if properties is None:
        raise ValueError("logical base metadata Properties are unavailable")
    name = _child_text(properties, "Name")
    if name != target.name:
        raise ValueError(
            f"logical base metadata name {name!r} does not match requested target {target.name!r}"
        )
    belonging = _child_text(properties, "ObjectBelonging")
    extended = _child_text(properties, "ExtendedConfigurationObject")
    if (belonging or "").casefold() == "adopted" or extended is not None:
        raise ValueError("logical metadata target is not an ordinary base-configuration object")
    uuid = _canonical_uuid(
        str(metadata_object.attrib.get("uuid", "")),
        "logical base object UUID",
    )
    return raw, uuid


def _real_root(path: Path) -> Path:
    root = Path(os.path.abspath(os.fspath(path)))
    info = root.lstat()
    reparse = bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or reparse:
        raise ValueError("logical base metadata root must be a real directory")
    return root


def _child(parent: ET.Element, name: str) -> ET.Element | None:
    return next((item for item in list(parent) if _local_name(item.tag) == name), None)


def _child_text(parent: ET.Element, name: str) -> str | None:
    child = _child(parent, name)
    if child is None or child.text is None:
        return None
    value = child.text.strip()
    return value or None


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _canonical_uuid(value: str, label: str) -> str:
    raw = value.strip().casefold()
    try:
        normalized = str(UUID(raw))
    except ValueError:
        raise ValueError(f"{label} must be a UUID") from None
    if raw != normalized:
        raise ValueError(f"{label} must use canonical UUID syntax")
    return normalized


def _unsupported(
    reason: str,
    *,
    direct_fallback_safe: bool = True,
) -> ExtensionMetadataTargetAssessment:
    return ExtensionMetadataTargetAssessment(
        False,
        reason,
        direct_fallback_safe=direct_fallback_safe,
    )


__all__ = [
    "ExtensionMetadataTargetAssessment",
    "ExtensionMetadataTargetBinding",
    "assert_materialized_target_binding",
    "assess_extension_metadata_target",
]
