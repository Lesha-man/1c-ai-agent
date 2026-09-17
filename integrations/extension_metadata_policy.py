from __future__ import annotations

import hashlib
import json
import os
import stat
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from tools.metadata import metadata_root_source_path
from tools.onec import ConfigurationTarget
from tools.workspace import WorkspacePath

from . import _workspace_atomic as atomic
from ._workspace_safe_io import read_source_anchored
from .effective_configuration import (
    EffectiveConfigurationError,
    ExistingExtensionInput,
    source_tree_fingerprint,
)

_MAX_SOURCE_BYTES = 8 * 1024 * 1024
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_SUPPORTED_OBJECT_TYPES = frozenset({"Catalog", "Document"})


class ExtensionMetadataPolicyError(ValueError):
    """Fail-closed result for repository-owned extension metadata binding."""

    def __init__(
        self,
        message: str,
        *,
        direct_fallback_safe: bool = False,
        representation_missing: bool = False,
    ) -> None:
        super().__init__(message)
        self.direct_fallback_safe = direct_fallback_safe
        self.representation_missing = representation_missing


@dataclass(frozen=True, slots=True)
class ExtensionMetadataBinding:
    """Immutable logical-base to task-extension adopted-object identity."""

    target: ConfigurationTarget
    source_path: WorkspacePath
    base_source_sha256: str
    extension_source_sha256: str
    base_object_uuid: str
    extension_object_uuid: str

    def __post_init__(self) -> None:
        if self.target.child_path:
            raise ValueError("extension metadata binding requires a top-level metadata target")
        if self.target.object_type not in _SUPPORTED_OBJECT_TYPES:
            raise ValueError("extension metadata binding has an unsupported object type")
        expected = metadata_root_source_path(self.target)
        if self.source_path != expected:
            raise ValueError("extension metadata binding source path does not match its target")
        for field_name in ("base_source_sha256", "extension_source_sha256"):
            value = getattr(self, field_name)
            if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
                raise ValueError(f"{field_name} must be a lowercase SHA-256")
        object.__setattr__(
            self,
            "base_object_uuid",
            _canonical_uuid(self.base_object_uuid, "base object UUID"),
        )
        object.__setattr__(
            self,
            "extension_object_uuid",
            _canonical_uuid(self.extension_object_uuid, "extension object UUID"),
        )
        if self.base_object_uuid == self.extension_object_uuid:
            raise ValueError("extension object UUID must differ from the base object UUID")

    @property
    def identity_sha256(self) -> str:
        """Stable mapping identity; mutable task-extension bytes are evidence, not identity."""

        payload = {
            "target": {
                "object_type": self.target.object_type,
                "name": self.target.name,
                "child_path": list(self.target.child_path),
            },
            "source_path": self.source_path.value,
            "base_source_sha256": self.base_source_sha256,
            "base_object_uuid": self.base_object_uuid,
            "extension_object_uuid": self.extension_object_uuid,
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
            "target": {
                "object_type": self.target.object_type,
                "name": self.target.name,
                "child_path": list(self.target.child_path),
            },
            "source_path": self.source_path.value,
            "base_source_sha256": self.base_source_sha256,
            "extension_source_sha256": self.extension_source_sha256,
            "base_object_uuid": self.base_object_uuid,
            "extension_object_uuid": self.extension_object_uuid,
            "identity_sha256": self.identity_sha256,
        }


def assess_extension_metadata_representation(
    base_root: Path,
    extension_root: Path,
    target: ConfigurationTarget,
    *,
    preexisting_extensions: tuple[ExistingExtensionInput, ...] = (),
) -> ExtensionMetadataBinding:
    """Prove one already-adopted Catalog/Document representation from source evidence.

    This function intentionally does not create native 1C XML. Missing task-extension
    representation is distinguished so a separate validated materializer can borrow the
    object before this assessment is repeated.
    """

    if target.child_path:
        raise ExtensionMetadataPolicyError(
            "extension metadata policy currently requires a top-level logical target"
        )
    if target.object_type not in _SUPPORTED_OBJECT_TYPES:
        raise ExtensionMetadataPolicyError(
            f"metadata object type is not repository-certified for extensions: {target.object_type}"
        )
    source_path = metadata_root_source_path(target)
    conflict = _preexisting_conflict(source_path, preexisting_extensions)
    if conflict is not None:
        raise ExtensionMetadataPolicyError(
            "effective configuration already contains the same metadata object in pre-existing "
            f"extension {conflict}; automatic precedence is not certified"
        )

    base = _root(base_root, "logical base")
    extension = _root(extension_root, "task extension")
    base_identity = _capture_identity(base, "logical base")
    extension_identity = _capture_identity(extension, "task extension")
    base_source = _required_source(
        base,
        base_identity,
        source_path,
        "logical base metadata",
        missing_fallback_safe=False,
        representation_missing=False,
    )
    extension_source = _required_source(
        extension,
        extension_identity,
        source_path,
        "task extension metadata",
        missing_fallback_safe=True,
        representation_missing=True,
    )

    base_object = _metadata_identity(
        base_source,
        target.object_type,
        target.name,
        "logical base metadata",
    )
    extension_object = _metadata_identity(
        extension_source,
        target.object_type,
        target.name,
        "task extension metadata",
    )
    if base_object.adopted or base_object.extended_uuid is not None:
        raise ExtensionMetadataPolicyError(
            "logical metadata target is not an ordinary base-configuration object"
        )
    if not extension_object.adopted:
        raise ExtensionMetadataPolicyError(
            "task extension metadata object is not marked ObjectBelonging=Adopted"
        )
    if extension_object.extended_uuid != base_object.uuid:
        raise ExtensionMetadataPolicyError(
            "task extension metadata object does not map to the logical base object UUID"
        )
    if extension_object.uuid == base_object.uuid:
        raise ExtensionMetadataPolicyError(
            "task extension metadata object UUID must differ from the base object UUID"
        )

    return ExtensionMetadataBinding(
        target=target,
        source_path=source_path,
        base_source_sha256=hashlib.sha256(base_source).hexdigest(),
        extension_source_sha256=hashlib.sha256(extension_source).hexdigest(),
        base_object_uuid=base_object.uuid,
        extension_object_uuid=extension_object.uuid,
    )


@dataclass(frozen=True, slots=True)
class _MetadataIdentity:
    uuid: str
    adopted: bool
    extended_uuid: str | None


def _metadata_identity(
    raw: bytes,
    object_type: str,
    expected_name: str,
    label: str,
) -> _MetadataIdentity:
    document = _xml(raw, label)
    objects = [item for item in list(document) if _local_name(item.tag) == object_type]
    if len(objects) != 1:
        raise ExtensionMetadataPolicyError(f"{label} must contain exactly one {object_type} object")
    metadata_object = objects[0]
    uuid = _canonical_uuid(str(metadata_object.attrib.get("uuid", "")), f"{label} UUID")
    properties = _child(metadata_object, "Properties")
    if properties is None:
        raise ExtensionMetadataPolicyError(f"{label} Properties are unavailable")
    name = _child_text(properties, "Name")
    if name != expected_name:
        raise ExtensionMetadataPolicyError(
            f"{label} name {name!r} does not match requested metadata identity {expected_name!r}"
        )
    belonging = _child_text(properties, "ObjectBelonging")
    extended = _child_text(properties, "ExtendedConfigurationObject")
    return _MetadataIdentity(
        uuid=uuid,
        adopted=belonging is not None and belonging.casefold() == "adopted",
        extended_uuid=(
            None
            if extended is None
            else _canonical_uuid(extended, f"{label} extended configuration UUID")
        ),
    )


def _preexisting_conflict(
    source_path: WorkspacePath,
    extensions: tuple[ExistingExtensionInput, ...],
) -> str | None:
    parts = tuple(source_path.value.split("/"))
    for extension in extensions:
        expected_fingerprint = extension.source_fingerprint
        if expected_fingerprint is None:
            raise ExtensionMetadataPolicyError(
                f"pre-existing extension {extension.name} has no immutable source fingerprint"
            )
        try:
            actual_fingerprint = source_tree_fingerprint(extension.source_root)
        except EffectiveConfigurationError as exc:
            raise ExtensionMetadataPolicyError(
                f"pre-existing extension {extension.name} source cannot be re-attested: {exc}"
            ) from None
        if actual_fingerprint != expected_fingerprint:
            raise ExtensionMetadataPolicyError(
                f"pre-existing extension {extension.name} changed after effective-state snapshot"
            )
        root = _root(extension.source_root, f"pre-existing extension {extension.name}")
        identity = _capture_identity(root, f"pre-existing extension {extension.name}")
        try:
            read_source_anchored(root, identity, parts)
        except FileNotFoundError:
            continue
        except (OSError, atomic.AnchoredPathError) as exc:
            raise ExtensionMetadataPolicyError(
                f"pre-existing extension {extension.name} metadata cannot be read safely: {exc}"
            ) from None
        return extension.name
    return None


def _required_source(
    root: Path,
    root_identity: atomic.RootIdentity,
    path: WorkspacePath,
    label: str,
    *,
    missing_fallback_safe: bool,
    representation_missing: bool,
) -> bytes:
    try:
        raw = read_source_anchored(root, root_identity, tuple(path.value.split("/")))
    except FileNotFoundError:
        raise ExtensionMetadataPolicyError(
            f"{label} is absent: {path.value}",
            direct_fallback_safe=missing_fallback_safe,
            representation_missing=representation_missing,
        ) from None
    except (OSError, atomic.AnchoredPathError) as exc:
        raise ExtensionMetadataPolicyError(f"{label} cannot be read safely: {exc}") from None
    if len(raw) > _MAX_SOURCE_BYTES:
        raise ExtensionMetadataPolicyError(f"{label} exceeds the bounded policy byte limit")
    return raw


def _capture_identity(root: Path, label: str) -> atomic.RootIdentity:
    try:
        return atomic.capture_root_identity(root)
    except OSError as exc:
        raise ExtensionMetadataPolicyError(
            f"{label} root identity cannot be captured: {exc}"
        ) from None


def _root(path: Path, label: str) -> Path:
    absolute = Path(os.path.abspath(path))
    try:
        info = absolute.lstat()
    except OSError as exc:
        raise ExtensionMetadataPolicyError(f"{label} root is unavailable: {exc}") from None
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
    ):
        raise ExtensionMetadataPolicyError(f"{label} root is unsafe")
    return absolute


def _xml(raw: bytes, label: str) -> ET.Element:
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ExtensionMetadataPolicyError(f"{label} contains prohibited DTD/entity declarations")
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ExtensionMetadataPolicyError(f"{label} is not valid XML: {exc}") from None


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
        raise ExtensionMetadataPolicyError(f"{label} must be a UUID") from None
    if raw != normalized:
        raise ExtensionMetadataPolicyError(f"{label} must use canonical UUID syntax")
    return normalized


__all__ = [
    "ExtensionMetadataBinding",
    "ExtensionMetadataPolicyError",
    "assess_extension_metadata_representation",
]
