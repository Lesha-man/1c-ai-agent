from __future__ import annotations

import hashlib
import os
import stat
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from tools.onec import ConfigurationTarget, SourcePath

from . import _workspace_atomic as atomic
from ._workspace_safe_io import read_source_anchored

_MAX_SOURCE_BYTES = 8 * 1024 * 1024
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_PARENT_TYPES = {
    "catalogs": "Catalog",
    "documents": "Document",
}


class FormExtensionPolicyError(ValueError):
    def __init__(self, message: str, *, direct_fallback_safe: bool = False) -> None:
        super().__init__(message)
        self.direct_fallback_safe = direct_fallback_safe


@dataclass(frozen=True, slots=True)
class FormBaseEvidence:
    representation_sha256: str
    parent_uuid: str
    form_uuid: str


@dataclass(frozen=True, slots=True)
class FormExtensionEvidence:
    base_representation_sha256: str
    extension_representation_sha256: str
    base_form_uuid: str
    extension_form_uuid: str


def assess_base_form_representation(
    base_root: Path,
    target: ConfigurationTarget,
    form_name: str,
) -> FormBaseEvidence:
    """Attest one authoritative managed-form identity from immutable logical-base source."""

    if target.child_path or target.object_type not in {"Catalog", "Document"}:
        raise FormExtensionPolicyError(
            "managed-form extension target must be one top-level Catalog or Document"
        )
    if (
        not form_name
        or len(form_name) > 128
        or not (
            (form_name[0] == "_" or form_name[0].isalpha())
            and all(char == "_" or char.isalpha() or char.isdigit() for char in form_name[1:])
        )
    ):
        raise FormExtensionPolicyError("managed-form name must be a portable 1C identifier")
    directory = "Catalogs" if target.object_type == "Catalog" else "Documents"
    parent_path = SourcePath(f"{directory}/{target.name}.xml")
    form_metadata_path = SourcePath(f"{directory}/{target.name}/Forms/{form_name}.xml")
    form_path = SourcePath(f"{directory}/{target.name}/Forms/{form_name}/Ext/Form.xml")
    base = _root(base_root, "logical base")
    try:
        base_identity = atomic.capture_root_identity(base)
    except OSError as exc:
        raise FormExtensionPolicyError(
            f"logical base root identity cannot be captured: {exc}"
        ) from None
    base_parent = _required_source(
        base,
        base_identity,
        parent_path,
        "logical base parent metadata",
        missing_fallback_safe=False,
    )
    base_form_metadata = _required_source(
        base,
        base_identity,
        form_metadata_path,
        "logical base form metadata",
        missing_fallback_safe=False,
    )
    base_form = _required_source(
        base,
        base_identity,
        form_path,
        "logical base form representation",
        missing_fallback_safe=False,
    )
    parent_identity = _metadata_identity(
        base_parent,
        target.object_type,
        target.name,
        "logical base parent metadata",
    )
    form_identity = _metadata_identity(
        base_form_metadata,
        "Form",
        form_name,
        "logical base form metadata",
        require_managed_form=True,
    )
    if parent_identity.adopted or parent_identity.extended_uuid is not None:
        raise FormExtensionPolicyError(
            "logical base form owner is not an ordinary base-configuration object"
        )
    if form_identity.adopted or form_identity.extended_uuid is not None:
        raise FormExtensionPolicyError(
            "logical base form is not an ordinary base-configuration form"
        )
    if form_name.casefold() not in _registered_forms(base_parent, target.object_type):
        raise FormExtensionPolicyError(
            "logical base parent metadata does not register the requested form"
        )
    _validate_form_document(base_form, require_base_form=False, label="logical base form")
    return FormBaseEvidence(
        _representation_sha256(
            (
                (parent_path, base_parent),
                (form_metadata_path, base_form_metadata),
                (form_path, base_form),
            )
        ),
        parent_identity.uuid,
        form_identity.uuid,
    )


def assess_form_extension_representation(
    base_root: Path,
    extension_root: Path,
    module_source: SourcePath,
) -> FormExtensionEvidence:
    """Validate one already-adopted managed form without generating native XML."""

    parts = tuple(module_source.value.split("/"))
    folded = tuple(item.casefold() for item in parts)
    if (
        len(parts) != 7
        or folded[0] not in _PARENT_TYPES
        or folded[2] != "forms"
        or folded[4:] != ("ext", "form", "module.bsl")
    ):
        raise FormExtensionPolicyError("form module source shape is not repository-certified")

    parent_kind = _PARENT_TYPES[folded[0]]
    parent_name = parts[1]
    form_name = parts[3]
    parent_path = SourcePath(f"{parts[0]}/{parent_name}.xml")
    form_metadata_path = SourcePath(f"{parts[0]}/{parent_name}/Forms/{form_name}.xml")
    form_path = SourcePath(f"{parts[0]}/{parent_name}/Forms/{form_name}/Ext/Form.xml")

    base = _root(base_root, "logical base")
    extension = _root(extension_root, "task extension")
    try:
        base_identity = atomic.capture_root_identity(base)
    except OSError as exc:
        raise FormExtensionPolicyError(
            f"logical base root identity cannot be captured: {exc}"
        ) from None
    try:
        extension_identity = atomic.capture_root_identity(extension)
    except OSError as exc:
        raise FormExtensionPolicyError(
            f"task extension root identity cannot be captured: {exc}"
        ) from None

    base_parent = _required_source(
        base,
        base_identity,
        parent_path,
        "logical base parent metadata",
        missing_fallback_safe=False,
    )
    base_form_metadata = _required_source(
        base,
        base_identity,
        form_metadata_path,
        "logical base form metadata",
        missing_fallback_safe=False,
    )
    base_form = _required_source(
        base,
        base_identity,
        form_path,
        "logical base form representation",
        missing_fallback_safe=False,
    )
    extension_parent = _required_source(
        extension,
        extension_identity,
        parent_path,
        "task extension parent metadata",
        missing_fallback_safe=True,
    )
    extension_form_metadata = _required_source(
        extension,
        extension_identity,
        form_metadata_path,
        "task extension form metadata",
        missing_fallback_safe=True,
    )
    extension_form = _required_source(
        extension,
        extension_identity,
        form_path,
        "task extension form representation",
        missing_fallback_safe=True,
    )

    base_parent_identity = _metadata_identity(
        base_parent,
        parent_kind,
        parent_name,
        "logical base parent metadata",
    )
    extension_parent_identity = _metadata_identity(
        extension_parent,
        parent_kind,
        parent_name,
        "task extension parent metadata",
    )
    base_form_identity = _metadata_identity(
        base_form_metadata,
        "Form",
        form_name,
        "logical base form metadata",
        require_managed_form=True,
    )
    extension_form_identity = _metadata_identity(
        extension_form_metadata,
        "Form",
        form_name,
        "task extension form metadata",
        require_managed_form=True,
    )

    if base_parent_identity.adopted or base_parent_identity.extended_uuid is not None:
        raise FormExtensionPolicyError(
            "logical base form owner is not an ordinary base-configuration object"
        )
    if not extension_parent_identity.adopted:
        raise FormExtensionPolicyError(
            "task extension form owner is not marked ObjectBelonging=Adopted"
        )
    if extension_parent_identity.extended_uuid != base_parent_identity.uuid:
        raise FormExtensionPolicyError(
            "task extension form owner does not map to the logical base object UUID"
        )
    if extension_parent_identity.uuid == base_parent_identity.uuid:
        raise FormExtensionPolicyError(
            "task extension form owner UUID must differ from the base object UUID"
        )

    if base_form_identity.adopted or base_form_identity.extended_uuid is not None:
        raise FormExtensionPolicyError(
            "logical base form is not an ordinary base-configuration form"
        )
    if not extension_form_identity.adopted:
        raise FormExtensionPolicyError("task extension form is not marked ObjectBelonging=Adopted")
    if extension_form_identity.extended_uuid != base_form_identity.uuid:
        raise FormExtensionPolicyError(
            "task extension form does not map to the logical base form UUID"
        )
    if extension_form_identity.uuid == base_form_identity.uuid:
        raise FormExtensionPolicyError(
            "task extension form UUID must differ from the base form UUID"
        )

    if form_name.casefold() not in _registered_forms(base_parent, parent_kind):
        raise FormExtensionPolicyError(
            "logical base parent metadata does not register the requested form"
        )
    if form_name.casefold() not in _registered_forms(extension_parent, parent_kind):
        raise FormExtensionPolicyError(
            "task extension parent metadata does not register the adopted form"
        )
    _validate_form_document(base_form, require_base_form=False, label="logical base form")
    _validate_form_document(
        extension_form,
        require_base_form=True,
        label="task extension adopted form",
    )

    return FormExtensionEvidence(
        _representation_sha256(
            (
                (parent_path, base_parent),
                (form_metadata_path, base_form_metadata),
                (form_path, base_form),
            )
        ),
        _representation_sha256(
            (
                (parent_path, extension_parent),
                (form_metadata_path, extension_form_metadata),
                (form_path, extension_form),
            )
        ),
        base_form_identity.uuid,
        extension_form_identity.uuid,
    )


@dataclass(frozen=True, slots=True)
class _MetadataIdentity:
    uuid: str
    adopted: bool
    extended_uuid: str | None


def _metadata_identity(
    raw: bytes,
    object_kind: str,
    expected_name: str,
    label: str,
    *,
    require_managed_form: bool = False,
) -> _MetadataIdentity:
    document = _xml(raw, label)
    objects = [item for item in list(document) if _local_name(item.tag) == object_kind]
    if len(objects) != 1:
        raise FormExtensionPolicyError(f"{label} must contain exactly one {object_kind} object")
    metadata_object = objects[0]
    uuid = _canonical_uuid(
        str(metadata_object.attrib.get("uuid", "")),
        f"{label} UUID",
    )
    properties = _child(metadata_object, "Properties")
    if properties is None:
        raise FormExtensionPolicyError(f"{label} Properties are unavailable")
    name = _child_text(properties, "Name")
    if name is None or name.casefold() != expected_name.casefold():
        raise FormExtensionPolicyError(f"{label} name does not match the requested identity")
    if require_managed_form:
        form_type = _child_text(properties, "FormType")
        if form_type is None or form_type.casefold() != "managed":
            raise FormExtensionPolicyError(f"{label} is not a managed form")
    belonging = _child_text(properties, "ObjectBelonging")
    extended = _child_text(properties, "ExtendedConfigurationObject")
    return _MetadataIdentity(
        uuid,
        belonging is not None and belonging.casefold() == "adopted",
        None if extended is None else _canonical_uuid(extended, f"{label} extended UUID"),
    )


def _registered_forms(raw: bytes, object_kind: str) -> frozenset[str]:
    document = _xml(raw, "form owner metadata")
    objects = [item for item in list(document) if _local_name(item.tag) == object_kind]
    if len(objects) != 1:
        raise FormExtensionPolicyError(
            "form owner metadata must contain exactly one requested object"
        )
    children = _child(objects[0], "ChildObjects")
    if children is None:
        return frozenset()
    result: list[str] = []
    for item in list(children):
        if _local_name(item.tag) != "Form":
            continue
        value = (item.text or "").strip()
        if not value:
            properties = _child(item, "Properties")
            value = "" if properties is None else (_child_text(properties, "Name") or "")
        if not value:
            raise FormExtensionPolicyError("registered form identity is empty")
        result.append(value.casefold())
    if len(result) != len(set(result)):
        raise FormExtensionPolicyError("form owner metadata contains duplicate form identities")
    return frozenset(result)


def is_semantically_empty_form_module(raw: bytes) -> bool:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    return not text.strip()


def _validate_form_document(raw: bytes, *, require_base_form: bool, label: str) -> None:
    root = _xml(raw, label)
    if _local_name(root.tag) != "Form":
        raise FormExtensionPolicyError(f"{label} root is not Form")
    has_base_form = any(_local_name(item.tag) == "BaseForm" for item in list(root))
    if require_base_form and not has_base_form:
        raise FormExtensionPolicyError(
            "task extension form is not an adopted BaseForm representation"
        )
    if not require_base_form and has_base_form:
        raise FormExtensionPolicyError(
            "logical base form unexpectedly contains an extension BaseForm wrapper"
        )


def _representation_sha256(items: tuple[tuple[SourcePath, bytes], ...]) -> str:
    digest = hashlib.sha256()
    for path, raw in items:
        name = path.value.encode("utf-8")
        digest.update(len(name).to_bytes(8, "big"))
        digest.update(name)
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    return digest.hexdigest()


def _required_source(
    root: Path,
    root_identity: atomic.RootIdentity,
    path: SourcePath,
    label: str,
    *,
    missing_fallback_safe: bool,
) -> bytes:
    try:
        raw = read_source_anchored(root, root_identity, tuple(path.value.split("/")))
    except FileNotFoundError:
        raise FormExtensionPolicyError(
            f"{label} is absent: {path.value}",
            direct_fallback_safe=missing_fallback_safe,
        ) from None
    except (OSError, atomic.AnchoredPathError) as exc:
        raise FormExtensionPolicyError(f"{label} cannot be read safely: {exc}") from None
    if len(raw) > _MAX_SOURCE_BYTES:
        raise FormExtensionPolicyError(f"{label} exceeds the bounded policy byte limit")
    return raw


def _root(path: Path, label: str) -> Path:
    absolute = Path(os.path.abspath(path))
    try:
        info = absolute.lstat()
    except OSError as exc:
        raise FormExtensionPolicyError(f"{label} root is unavailable: {exc}") from None
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
    ):
        raise FormExtensionPolicyError(f"{label} root is unsafe")
    return absolute


def _xml(raw: bytes, label: str) -> ET.Element:
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise FormExtensionPolicyError(f"{label} contains prohibited DTD/entity declarations")
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise FormExtensionPolicyError(f"{label} is not valid XML: {exc}") from None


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
        raise FormExtensionPolicyError(f"{label} must be a UUID") from None
    if raw != normalized:
        raise FormExtensionPolicyError(f"{label} must use canonical UUID syntax")
    return normalized


__all__ = [
    "FormBaseEvidence",
    "FormExtensionEvidence",
    "FormExtensionPolicyError",
    "assess_base_form_representation",
    "assess_form_extension_representation",
]
