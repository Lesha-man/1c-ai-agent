from __future__ import annotations

import hashlib
import json
import os
import stat
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from uuid import UUID

from tools.metadata_inspection import (
    MetadataInspection,
    MetadataInspectionError,
    MetadataInspectionFailureKind,
    MetadataInspectionRequest,
    MetadataModule,
    MetadataOwnership,
)
from tools.onec import ConfigurationTarget, SourcePath

from . import _workspace_atomic as atomic
from ._workspace_safe_io import read_source_anchored
from .effective_configuration import ExistingExtensionInput
from .form_extension_policy import (
    FormExtensionPolicyError,
    assess_form_extension_representation,
)
from .metadata_inspection import inspect_metadata_source

_MAX_POLICY_SOURCE_BYTES = 8 * 1024 * 1024
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class ExtensionModuleClass(StrEnum):
    MANAGED_APPLICATION = "managed-application"
    COMMON_MODULE = "common-module"
    CATALOG_OBJECT = "catalog-object"
    CATALOG_MANAGER = "catalog-manager"
    DOCUMENT_OBJECT = "document-object"
    DOCUMENT_MANAGER = "document-manager"
    FORM_MODULE = "form-module"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ExtensionModuleBinding:
    logical_source: SourcePath
    physical_source: SourcePath
    module_class: ExtensionModuleClass
    base_module_sha256: str
    extension_module_sha256: str
    base_metadata_sha256: str | None = None
    extension_metadata_sha256: str | None = None
    base_object_uuid: str | None = None
    extension_object_uuid: str | None = None

    def __post_init__(self) -> None:
        for field_name in (
            "base_module_sha256",
            "extension_module_sha256",
            "base_metadata_sha256",
            "extension_metadata_sha256",
        ):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _sha256(value, field_name))
        for field_name in ("base_object_uuid", "extension_object_uuid"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _canonical_uuid(value, field_name))
        if self.logical_source != self.physical_source:
            raise ValueError("initial extension module support requires identity path mapping")
        supported_classes = {
            ExtensionModuleClass.MANAGED_APPLICATION,
            ExtensionModuleClass.COMMON_MODULE,
            ExtensionModuleClass.FORM_MODULE,
        }
        classified, _ = _classify(self.logical_source)
        if self.module_class not in supported_classes or classified is not self.module_class:
            raise ValueError(
                "extension binding module class must match a repository-certified source shape"
            )
        if self.module_class in {
            ExtensionModuleClass.COMMON_MODULE,
            ExtensionModuleClass.FORM_MODULE,
        }:
            required = (
                self.base_metadata_sha256,
                self.extension_metadata_sha256,
                self.base_object_uuid,
                self.extension_object_uuid,
            )
            if any(value is None for value in required):
                raise ValueError("adopted module binding requires metadata and object identity")

    @property
    def identity_sha256(self) -> str:
        """Immutable mapping identity; mutable extension BSL bytes are intentionally excluded."""

        payload = {
            "logical_source": self.logical_source.value,
            "physical_source": self.physical_source.value,
            "module_class": self.module_class.value,
            "base_module_sha256": self.base_module_sha256,
            "base_metadata_sha256": self.base_metadata_sha256,
            "extension_metadata_sha256": self.extension_metadata_sha256,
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
            "logical_source": self.logical_source.value,
            "physical_source": self.physical_source.value,
            "module_class": self.module_class.value,
            "base_module_sha256": self.base_module_sha256,
            "extension_module_sha256": self.extension_module_sha256,
            "base_metadata_sha256": self.base_metadata_sha256,
            "extension_metadata_sha256": self.extension_metadata_sha256,
            "base_object_uuid": self.base_object_uuid,
            "extension_object_uuid": self.extension_object_uuid,
            "identity_sha256": self.identity_sha256,
        }


@dataclass(frozen=True, slots=True)
class ExtensionModuleAssessment:
    supported: bool
    reason: str
    binding: ExtensionModuleBinding | None = None
    direct_fallback_safe: bool = True

    def __post_init__(self) -> None:
        if not self.reason.strip():
            raise ValueError("extension module assessment reason must be non-empty")
        if self.supported != (self.binding is not None):
            raise ValueError("supported extension assessment requires exactly one binding")
        if self.supported and not self.direct_fallback_safe:
            raise ValueError("supported extension assessment cannot forbid direct fallback")


def assess_extension_module(
    base_root: Path,
    extension_root: Path,
    logical_source: SourcePath,
    *,
    preexisting_extensions: tuple[ExistingExtensionInput, ...] = (),
) -> ExtensionModuleAssessment:
    """Prove a bounded task-owned extension module representation from source evidence."""

    base = Path(os.path.abspath(base_root))
    extension = Path(os.path.abspath(extension_root))
    module_class, target = _classify(logical_source)
    conflict = _preexisting_conflict(logical_source, preexisting_extensions)
    if conflict is not None:
        return _unsupported(
            "effective configuration already contains the same module/form representation in "
            f"pre-existing extension {conflict}; automatic precedence is not certified",
            direct_fallback_safe=False,
        )
    if module_class is ExtensionModuleClass.UNKNOWN:
        return _unsupported(
            f"source {logical_source.value} is not a supported extension module shape"
        )
    if module_class in {
        ExtensionModuleClass.CATALOG_OBJECT,
        ExtensionModuleClass.CATALOG_MANAGER,
        ExtensionModuleClass.DOCUMENT_OBJECT,
        ExtensionModuleClass.DOCUMENT_MANAGER,
    }:
        return _unsupported(
            f"{module_class.value} extension mechanics are recognized but not repository-certified"
        )

    try:
        base_module = _read_bounded(base, logical_source, "base module")
    except (OSError, atomic.AnchoredPathError, ValueError) as exc:
        return _unsupported(
            f"logical base module evidence is unavailable or unsafe: {exc}",
            direct_fallback_safe=False,
        )
    try:
        extension_module = _read_bounded(extension, logical_source, "task extension module")
    except FileNotFoundError:
        return _unsupported(
            f"task extension does not own the requested module source: {logical_source.value}"
        )
    except (OSError, atomic.AnchoredPathError, ValueError) as exc:
        return _unsupported(
            f"task extension module evidence is unavailable or unsafe: {exc}",
            direct_fallback_safe=False,
        )

    if module_class is ExtensionModuleClass.MANAGED_APPLICATION:
        return ExtensionModuleAssessment(
            True,
            "managed application module remains the legacy repository-certified extension surface",
            ExtensionModuleBinding(
                logical_source,
                logical_source,
                module_class,
                hashlib.sha256(base_module).hexdigest(),
                hashlib.sha256(extension_module).hexdigest(),
            ),
        )

    if module_class is ExtensionModuleClass.FORM_MODULE:
        try:
            evidence = assess_form_extension_representation(base, extension, logical_source)
        except FormExtensionPolicyError as exc:
            return _unsupported(
                f"form-module adoption evidence is unavailable or invalid: {exc}",
                direct_fallback_safe=exc.direct_fallback_safe,
            )
        return ExtensionModuleAssessment(
            True,
            "form-module code is bound to an already-adopted managed form representation",
            ExtensionModuleBinding(
                logical_source,
                logical_source,
                module_class,
                hashlib.sha256(base_module).hexdigest(),
                hashlib.sha256(extension_module).hexdigest(),
                evidence.base_representation_sha256,
                evidence.extension_representation_sha256,
                evidence.base_form_uuid,
                evidence.extension_form_uuid,
            ),
        )

    if target is None:
        return _unsupported("typed extension module target is unavailable")

    try:
        base_inspection = inspect_metadata_source(
            base,
            MetadataInspectionRequest(target, MetadataOwnership.BASE),
            source_revision="extension-policy-base",
            ownership=MetadataOwnership.BASE,
        )
    except (MetadataInspectionError, OSError, atomic.AnchoredPathError, ValueError) as exc:
        return _unsupported(
            f"logical base metadata evidence is unavailable or invalid: {exc}",
            direct_fallback_safe=False,
        )
    try:
        extension_inspection = inspect_metadata_source(
            extension,
            MetadataInspectionRequest(target, MetadataOwnership.EXTENSION),
            source_revision="extension-policy-task",
            ownership=MetadataOwnership.EXTENSION,
        )
    except MetadataInspectionError as exc:
        if exc.kind is MetadataInspectionFailureKind.NOT_FOUND:
            return _unsupported(
                f"task extension has no adopted metadata representation for {target.reference}"
            )
        return _unsupported(
            f"task extension metadata evidence is unavailable or invalid: {exc}",
            direct_fallback_safe=False,
        )
    except (OSError, atomic.AnchoredPathError, ValueError) as exc:
        return _unsupported(
            f"task extension metadata evidence is unavailable or invalid: {exc}",
            direct_fallback_safe=False,
        )

    try:
        base_uuid, base_adopted, base_extended = _metadata_identity(base, base_inspection)
        extension_uuid, extension_adopted, extension_extended = _metadata_identity(
            extension,
            extension_inspection,
        )
    except (OSError, atomic.AnchoredPathError, ValueError) as exc:
        return _unsupported(
            f"metadata identity evidence is unavailable or invalid: {exc}",
            direct_fallback_safe=False,
        )

    if base_adopted or base_extended is not None:
        return _unsupported(
            "logical base target is not an ordinary base-configuration object",
            direct_fallback_safe=False,
        )
    if not extension_adopted:
        return _unsupported(
            "task extension object is not marked ObjectBelonging=Adopted",
            direct_fallback_safe=False,
        )
    if extension_extended != base_uuid:
        return _unsupported(
            "task extension ExtendedConfigurationObject does not match the logical base object UUID",
            direct_fallback_safe=False,
        )
    if extension_uuid == base_uuid:
        return _unsupported(
            "task extension object UUID must be distinct from the base object UUID",
            direct_fallback_safe=False,
        )
    if _module_evidence(base_inspection, logical_source) is None:
        return _unsupported(
            "logical base metadata does not prove the requested module source",
            direct_fallback_safe=False,
        )
    if _module_evidence(extension_inspection, logical_source) is None:
        return _unsupported(
            "task extension metadata does not prove the requested module source",
            direct_fallback_safe=False,
        )

    if module_class is ExtensionModuleClass.COMMON_MODULE:
        base_execution = base_inspection.common_module_execution
        extension_execution = extension_inspection.common_module_execution
        if base_execution is None or base_execution.client_managed_application is not True:
            return _unsupported(
                "common module is not a managed-client module; server-only interception remains "
                "unsupported"
            )
        if extension_execution is not None:
            incompatible = _incompatible_common_module_property(
                base_execution,
                extension_execution,
            )
            if incompatible == "client_managed_application":
                return _unsupported(
                    "task extension explicitly disables managed-client execution for the adopted "
                    "common module"
                )
            if incompatible is not None:
                return _unsupported(
                    "task extension common-module execution property is incompatible with "
                    f"the logical base module: {incompatible}"
                )

    return ExtensionModuleAssessment(
        True,
        f"{module_class.value} has a repository-verifiable adopted task-extension representation",
        ExtensionModuleBinding(
            logical_source,
            logical_source,
            module_class,
            hashlib.sha256(base_module).hexdigest(),
            hashlib.sha256(extension_module).hexdigest(),
            base_inspection.provenance.source_sha256,
            extension_inspection.provenance.source_sha256,
            base_uuid,
            extension_uuid,
        ),
    )


def _classify(
    source: SourcePath,
) -> tuple[ExtensionModuleClass, ConfigurationTarget | None]:
    parts = tuple(source.value.split("/"))
    folded = tuple(item.casefold() for item in parts)
    if folded == ("ext", "managedapplicationmodule.bsl"):
        return ExtensionModuleClass.MANAGED_APPLICATION, None
    if (
        len(parts) == 4
        and folded[0] == "commonmodules"
        and folded[2:]
        == (
            "ext",
            "module.bsl",
        )
    ):
        return ExtensionModuleClass.COMMON_MODULE, ConfigurationTarget(
            "CommonModule",
            parts[1],
        )
    if len(parts) == 4 and folded[0] == "catalogs" and folded[2] == "ext":
        if folded[3] == "objectmodule.bsl":
            return ExtensionModuleClass.CATALOG_OBJECT, ConfigurationTarget("Catalog", parts[1])
        if folded[3] == "managermodule.bsl":
            return ExtensionModuleClass.CATALOG_MANAGER, ConfigurationTarget("Catalog", parts[1])
    if len(parts) == 4 and folded[0] == "documents" and folded[2] == "ext":
        if folded[3] == "objectmodule.bsl":
            return ExtensionModuleClass.DOCUMENT_OBJECT, ConfigurationTarget("Document", parts[1])
        if folded[3] == "managermodule.bsl":
            return ExtensionModuleClass.DOCUMENT_MANAGER, ConfigurationTarget("Document", parts[1])
    if (
        len(parts) == 7
        and folded[0] in {"catalogs", "documents"}
        and folded[2] == "forms"
        and folded[4:] == ("ext", "form", "module.bsl")
    ):
        return ExtensionModuleClass.FORM_MODULE, None
    return ExtensionModuleClass.UNKNOWN, None


def _module_evidence(
    inspection: MetadataInspection,
    source: SourcePath,
) -> MetadataModule | None:
    return next((item for item in inspection.modules if item.source_path == source), None)


def _metadata_identity(
    root: Path,
    inspection: MetadataInspection,
) -> tuple[str, bool, str | None]:
    raw = _read_bounded(root, inspection.provenance.source_path, "metadata object")
    if hashlib.sha256(raw).hexdigest() != inspection.provenance.source_sha256:
        raise ValueError(
            "metadata object changed between normalized inspection and identity parsing"
        )
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("metadata identity source contains prohibited DTD/entity declarations")
    try:
        document = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError(f"metadata identity source is not valid XML: {exc}") from None
    object_name = inspection.object_kind.value
    objects = [item for item in list(document) if _local_name(item.tag) == object_name]
    if len(objects) != 1:
        raise ValueError("metadata identity source must contain exactly one requested object")
    metadata_object = objects[0]
    uuid = _canonical_uuid(
        str(metadata_object.attrib.get("uuid", "")),
        "metadata object UUID",
    )
    properties = next(
        (item for item in list(metadata_object) if _local_name(item.tag) == "Properties"),
        None,
    )
    if properties is None:
        raise ValueError("metadata object Properties are unavailable")
    belonging = _child_text(properties, "ObjectBelonging")
    extended = _child_text(properties, "ExtendedConfigurationObject")
    adopted = belonging is not None and belonging.casefold() == "adopted"
    return (
        uuid,
        adopted,
        None if extended is None else _canonical_uuid(extended, "ExtendedConfigurationObject UUID"),
    )


def _read_bounded(root: Path, path: SourcePath, label: str) -> bytes:
    absolute = Path(os.path.abspath(root))
    if not _real_directory(absolute):
        raise ValueError(f"{label} root is unavailable or unsafe")
    identity = atomic.capture_root_identity(absolute)
    raw = read_source_anchored(absolute, identity, tuple(path.value.split("/")))
    if len(raw) > _MAX_POLICY_SOURCE_BYTES:
        raise ValueError(f"{label} exceeds the extension policy byte bound")
    return raw


def _incompatible_common_module_property(
    base: object,
    extension: object,
) -> str | None:
    fields = (
        "global_",
        "client_managed_application",
        "server",
        "external_connection",
        "client_ordinary_application",
        "server_call",
        "privileged",
        "return_values_reuse",
    )
    for field_name in fields:
        extension_value = getattr(extension, field_name)
        if extension_value is not None and extension_value != getattr(base, field_name):
            return field_name
    return None


def _preexisting_conflict(
    source: SourcePath,
    extensions: tuple[ExistingExtensionInput, ...],
) -> str | None:
    relatives = _conflict_paths(source)
    for extension in extensions:
        for relative in relatives:
            candidate = extension.source_root / relative
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                return extension.name
            if stat.S_ISLNK(info.st_mode) or bool(
                getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
            ):
                return extension.name
            if stat.S_ISREG(info.st_mode):
                return extension.name
    return None


def _conflict_paths(source: SourcePath) -> tuple[Path, ...]:
    parts = tuple(source.value.split("/"))
    folded = tuple(item.casefold() for item in parts)
    paths = [Path(*parts)]
    if (
        len(parts) == 7
        and folded[0] in {"catalogs", "documents"}
        and folded[2] == "forms"
        and folded[4:] == ("ext", "form", "module.bsl")
    ):
        paths.extend(
            (
                Path(parts[0], parts[1], "Forms", f"{parts[3]}.xml"),
                Path(parts[0], parts[1], "Forms", parts[3], "Ext", "Form.xml"),
            )
        )
    return tuple(paths)


def _unsupported(
    reason: str,
    *,
    direct_fallback_safe: bool = True,
) -> ExtensionModuleAssessment:
    return ExtensionModuleAssessment(
        False,
        reason,
        direct_fallback_safe=direct_fallback_safe,
    )


def _child_text(parent: ET.Element, name: str) -> str | None:
    child = next((item for item in list(parent) if _local_name(item.tag) == name), None)
    if child is None or child.text is None:
        return None
    normalized = child.text.strip()
    return normalized or None


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _real_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
    )


def _canonical_uuid(value: str, label: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} must be text")
    raw = value.strip().casefold()
    try:
        normalized = str(UUID(raw))
    except ValueError:
        raise ValueError(f"{label} must be a UUID") from None
    if raw != normalized:
        raise ValueError(f"{label} must use canonical UUID syntax")
    return normalized


def _sha256(value: str, label: str) -> str:
    digest = value.casefold()
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError(f"{label} must be SHA-256")
    return digest


__all__ = [
    "ExtensionModuleAssessment",
    "ExtensionModuleBinding",
    "ExtensionModuleClass",
    "assess_extension_module",
]
