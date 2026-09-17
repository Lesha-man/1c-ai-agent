from __future__ import annotations

import hashlib
import os
import stat
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path

from tools.metadata_inspection import (
    MAX_METADATA_FORMS,
    MAX_METADATA_MEMBERS,
    MAX_METADATA_MODULES,
    MAX_METADATA_RECORDERS,
    MAX_TABULAR_ATTRIBUTES,
    MAX_TABULAR_SECTIONS,
    MAX_TYPE_SUMMARY_CHARS,
    CommonModuleExecution,
    MetadataInspection,
    MetadataInspectionError,
    MetadataInspectionFailureKind,
    MetadataInspectionProvenance,
    MetadataInspectionRequest,
    MetadataMember,
    MetadataMemberKind,
    MetadataModule,
    MetadataObjectKind,
    MetadataOwnership,
    MetadataTabularSection,
)
from tools.onec import ConfigurationTarget, SourcePath

from . import _workspace_atomic as atomic
from ._workspace_safe_io import read_source_anchored

_MAX_METADATA_SOURCE_BYTES = 8 * 1024 * 1024
_MAX_MODULE_SOURCE_BYTES = 8 * 1024 * 1024
_MAX_CANDIDATE_ENTRIES = 4096
_REPARSE_POINT = 0x400
_TYPE_LEAF_LIMIT = 16
_TYPE_TRUNCATION_MARKER = "; ... [type summary truncated]"
_OBJECT_DIRS = {
    MetadataObjectKind.CATALOG: "Catalogs",
    MetadataObjectKind.DOCUMENT: "Documents",
    MetadataObjectKind.INFORMATION_REGISTER: "InformationRegisters",
    MetadataObjectKind.ACCUMULATION_REGISTER: "AccumulationRegisters",
    MetadataObjectKind.COMMON_MODULE: "CommonModules",
}
_MODULE_FILES = {
    MetadataObjectKind.CATALOG: (
        ("ObjectModule", "Ext/ObjectModule.bsl"),
        ("ManagerModule", "Ext/ManagerModule.bsl"),
    ),
    MetadataObjectKind.DOCUMENT: (
        ("ObjectModule", "Ext/ObjectModule.bsl"),
        ("ManagerModule", "Ext/ManagerModule.bsl"),
    ),
    MetadataObjectKind.INFORMATION_REGISTER: (
        ("RecordSetModule", "Ext/RecordSetModule.bsl"),
        ("ManagerModule", "Ext/ManagerModule.bsl"),
    ),
    MetadataObjectKind.ACCUMULATION_REGISTER: (
        ("RecordSetModule", "Ext/RecordSetModule.bsl"),
        ("ManagerModule", "Ext/ManagerModule.bsl"),
    ),
    MetadataObjectKind.COMMON_MODULE: (("Module", "Ext/Module.bsl"),),
}


def inspect_metadata_source(
    source_root: Path,
    request: MetadataInspectionRequest,
    *,
    source_revision: str,
    ownership: MetadataOwnership = MetadataOwnership.BASE,
) -> MetadataInspection:
    """Read one exported 1C metadata object into a bounded provider-neutral view."""

    try:
        kind = MetadataObjectKind(request.target.object_type)
    except ValueError:
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.UNSUPPORTED_KIND,
            f"unsupported metadata object kind: {request.target.object_type}",
        ) from None
    if request.ownership is not None and request.ownership is not ownership:
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.NOT_FOUND,
            f"requested metadata ownership {request.ownership.value} is not present in this source scope",
        )
    root = Path(os.path.abspath(source_root))
    if not _real_directory(root):
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.SOURCE_UNAVAILABLE,
            "metadata source root is unavailable or unsafe",
        )
    try:
        root_identity = atomic.capture_root_identity(root)
    except OSError as exc:
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.SOURCE_UNAVAILABLE,
            f"metadata source root identity cannot be captured: {exc}",
        ) from None

    source_path = _find_source(root, kind, request.target.name)
    source = _read_bounded_source(
        root,
        root_identity,
        source_path,
        _MAX_METADATA_SOURCE_BYTES,
        "metadata source object",
    )
    if b"<!DOCTYPE" in source.upper() or b"<!ENTITY" in source.upper():
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.MALFORMED_SOURCE,
            "metadata source contains prohibited DTD/entity declarations",
        )
    try:
        document = ET.fromstring(source)
    except ET.ParseError as exc:
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.MALFORMED_SOURCE,
            f"metadata source is not valid XML: {exc}",
        ) from None

    objects = [item for item in list(document) if _local_name(item.tag) == kind.value]
    if len(objects) != 1:
        failure = (
            MetadataInspectionFailureKind.NOT_FOUND
            if not objects
            else MetadataInspectionFailureKind.AMBIGUOUS
        )
        raise MetadataInspectionError(
            failure,
            f"metadata source must contain exactly one {kind.value} object",
        )
    metadata_object = objects[0]
    properties = _required_child(metadata_object, "Properties")
    object_name = _child_text(properties, "Name")
    if object_name is None or object_name.casefold() != request.target.name.casefold():
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.NOT_FOUND,
            "metadata source object identity does not match the requested target",
        )

    child_objects = _first_child(metadata_object, "ChildObjects")
    children = [] if child_objects is None else list(child_objects)
    attributes, omitted_attributes = _members(
        children,
        "Attribute",
        MetadataMemberKind.ATTRIBUTE,
        MAX_METADATA_MEMBERS,
    )
    dimensions, omitted_dimensions = _members(
        children,
        "Dimension",
        MetadataMemberKind.DIMENSION,
        MAX_METADATA_MEMBERS,
    )
    resources, omitted_resources = _members(
        children,
        "Resource",
        MetadataMemberKind.RESOURCE,
        MAX_METADATA_MEMBERS,
    )
    tabular_sections, omitted_sections, omitted_table_attributes = _tabular_sections(children)
    forms, omitted_forms = _named_children(children, "Form", MAX_METADATA_FORMS)
    modules, omitted_modules = _modules(root, root_identity, source_path, kind, forms)
    recorders, omitted_recorders = _recorders(properties)
    try:
        common_module_execution = (
            _common_module_execution(properties)
            if kind is MetadataObjectKind.COMMON_MODULE
            else None
        )
        omitted = sum(
            (
                omitted_attributes,
                omitted_dimensions,
                omitted_resources,
                omitted_sections,
                omitted_table_attributes,
                omitted_forms,
                omitted_modules,
                omitted_recorders,
            )
        )
        return MetadataInspection(
            target=ConfigurationTarget(kind.value, object_name),
            object_kind=kind,
            ownership=ownership,
            provenance=MetadataInspectionProvenance(
                source_path,
                source_revision,
                hashlib.sha256(source).hexdigest(),
            ),
            attributes=attributes,
            tabular_sections=tabular_sections,
            dimensions=dimensions,
            resources=resources,
            forms=forms,
            modules=modules,
            periodicity=_optional_text(properties, "Periodicity"),
            write_mode=_optional_text(properties, "WriteMode"),
            register_type=_optional_text(properties, "RegisterType"),
            recorders=recorders,
            common_module_execution=common_module_execution,
            omitted_member_count=omitted,
        )
    except ValueError as exc:
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.MALFORMED_SOURCE,
            f"metadata source violates the normalized inspection contract: {exc}",
        ) from None


def _find_source(root: Path, kind: MetadataObjectKind, name: str) -> SourcePath:
    directory = root / _OBJECT_DIRS[kind]
    if not _real_directory(directory):
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.NOT_FOUND,
            f"metadata source directory for {kind.value} is absent",
        )
    try:
        entries = list(directory.iterdir())
    except OSError as exc:
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.SOURCE_UNAVAILABLE,
            f"metadata source directory cannot be read: {exc}",
        ) from None
    if len(entries) > _MAX_CANDIDATE_ENTRIES:
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.SOURCE_UNAVAILABLE,
            "metadata source directory exceeds the bounded inspection candidate limit",
        )
    matches = sorted(
        (
            item.name
            for item in entries
            if item.suffix.casefold() == ".xml" and item.stem.casefold() == name.casefold()
        ),
        key=lambda item: (item.casefold(), item),
    )
    if not matches:
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.NOT_FOUND,
            f"metadata source object not found: {kind.value}.{name}",
        )
    if len(matches) != 1:
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.AMBIGUOUS,
            f"multiple metadata source objects match {kind.value}.{name}",
        )
    return SourcePath(f"{_OBJECT_DIRS[kind]}/{matches[0]}")


def _read_bounded_source(
    root: Path,
    root_identity: atomic.RootIdentity,
    path: SourcePath,
    max_bytes: int,
    label: str,
) -> bytes:
    try:
        source = read_source_anchored(root, root_identity, tuple(path.value.split("/")))
    except (OSError, atomic.AnchoredPathError) as exc:
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.SOURCE_UNAVAILABLE,
            f"{label} cannot be read safely: {exc}",
        ) from None
    if len(source) > max_bytes:
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.SOURCE_UNAVAILABLE,
            f"{label} exceeds its bounded inspection limit",
        )
    return source


def _read_optional_bounded_source(
    root: Path,
    root_identity: atomic.RootIdentity,
    path: SourcePath,
    max_bytes: int,
    label: str,
) -> bytes | None:
    current = root
    parts = tuple(path.value.split("/"))
    for index, component in enumerate(parts):
        current = current / component
        try:
            info = current.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise MetadataInspectionError(
                MetadataInspectionFailureKind.SOURCE_UNAVAILABLE,
                f"{label} cannot be inspected safely: {exc}",
            ) from None
        if stat.S_ISLNK(info.st_mode) or bool(
            getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
        ):
            raise MetadataInspectionError(
                MetadataInspectionFailureKind.SOURCE_UNAVAILABLE,
                f"{label} path contains a link/reparse point",
            )
        is_last = index == len(parts) - 1
        if is_last and not stat.S_ISREG(info.st_mode):
            raise MetadataInspectionError(
                MetadataInspectionFailureKind.SOURCE_UNAVAILABLE,
                f"{label} path is not a safe regular file",
            )
        if not is_last and not stat.S_ISDIR(info.st_mode):
            raise MetadataInspectionError(
                MetadataInspectionFailureKind.SOURCE_UNAVAILABLE,
                f"{label} parent path is not a safe directory",
            )
    return _read_bounded_source(root, root_identity, path, max_bytes, label)


def _members(
    children: list[ET.Element],
    element_name: str,
    kind: MetadataMemberKind,
    limit: int,
) -> tuple[tuple[MetadataMember, ...], int]:
    result: list[MetadataMember] = []
    for item in children:
        if _local_name(item.tag) != element_name:
            continue
        properties = _required_child(item, "Properties")
        name = _required_text(properties, "Name")
        try:
            result.append(MetadataMember(name, kind, _type_summary(properties)))
        except ValueError as exc:
            raise MetadataInspectionError(
                MetadataInspectionFailureKind.MALFORMED_SOURCE,
                f"invalid {element_name} metadata: {exc}",
            ) from None
    result.sort(key=lambda item: (item.name.casefold(), item.name))
    _reject_duplicate_names(result, element_name)
    return tuple(result[:limit]), max(0, len(result) - limit)


def _tabular_sections(
    children: list[ET.Element],
) -> tuple[tuple[MetadataTabularSection, ...], int, int]:
    result: list[MetadataTabularSection] = []
    omitted_attributes = 0
    for item in children:
        if _local_name(item.tag) != "TabularSection":
            continue
        properties = _required_child(item, "Properties")
        name = _required_text(properties, "Name")
        nested = _first_child(item, "ChildObjects")
        nested_children = [] if nested is None else list(nested)
        attributes, omitted = _members(
            nested_children,
            "Attribute",
            MetadataMemberKind.ATTRIBUTE,
            MAX_TABULAR_ATTRIBUTES,
        )
        omitted_attributes += omitted
        try:
            result.append(MetadataTabularSection(name, attributes, omitted))
        except ValueError as exc:
            raise MetadataInspectionError(
                MetadataInspectionFailureKind.MALFORMED_SOURCE,
                f"invalid TabularSection metadata: {exc}",
            ) from None
    result.sort(key=lambda item: (item.name.casefold(), item.name))
    _reject_duplicate_names(result, "TabularSection")
    omitted_sections = max(0, len(result) - MAX_TABULAR_SECTIONS)
    kept = tuple(result[:MAX_TABULAR_SECTIONS])
    if omitted_sections:
        omitted_attributes += sum(
            len(item.attributes) + item.omitted_attribute_count
            for item in result[MAX_TABULAR_SECTIONS:]
        )
    return kept, omitted_sections, omitted_attributes


def _named_children(
    children: list[ET.Element],
    element_name: str,
    limit: int,
) -> tuple[tuple[str, ...], int]:
    values: list[str] = []
    for item in children:
        if _local_name(item.tag) != element_name:
            continue
        properties = _first_child(item, "Properties")
        if properties is not None:
            values.append(_required_text(properties, "Name"))
            continue
        value = (item.text or "").strip()
        if list(item) or not value:
            raise MetadataInspectionError(
                MetadataInspectionFailureKind.MALFORMED_SOURCE,
                f"{element_name} metadata is missing a valid scalar name or Properties/Name",
            )
        values.append(value)
    values.sort(key=lambda item: (item.casefold(), item))
    _reject_duplicate_strings(values, element_name)
    return tuple(values[:limit]), max(0, len(values) - limit)


def _modules(
    root: Path,
    root_identity: atomic.RootIdentity,
    source_path: SourcePath,
    kind: MetadataObjectKind,
    forms: tuple[str, ...],
) -> tuple[tuple[MetadataModule, ...], int]:
    base = source_path.value.removesuffix(".xml")
    candidates: list[tuple[str, str, str | None]] = [
        (name, suffix, None) for name, suffix in _MODULE_FILES[kind]
    ]
    if kind is not MetadataObjectKind.COMMON_MODULE:
        candidates.extend(
            ("FormModule", f"Forms/{form}/Ext/Form/Module.bsl", form) for form in forms
        )
    result: list[MetadataModule] = []
    for name, suffix, owner in candidates:
        relative = SourcePath(f"{base}/{suffix}")
        module_source = _read_optional_bounded_source(
            root,
            root_identity,
            relative,
            _MAX_MODULE_SOURCE_BYTES,
            "metadata module",
        )
        if module_source is None:
            continue
        try:
            result.append(
                MetadataModule(
                    name,
                    relative,
                    hashlib.sha256(module_source).hexdigest(),
                    owner,
                )
            )
        except ValueError as exc:
            raise MetadataInspectionError(
                MetadataInspectionFailureKind.MALFORMED_SOURCE,
                f"invalid metadata module evidence: {exc}",
            ) from None
    result.sort(
        key=lambda item: (
            "" if item.owner is None else item.owner.casefold(),
            item.name.casefold(),
            item.name,
        )
    )
    return tuple(result[:MAX_METADATA_MODULES]), max(0, len(result) - MAX_METADATA_MODULES)


def _recorders(properties: ET.Element) -> tuple[tuple[str, ...], int]:
    recorders = _first_child(properties, "Recorders")
    if recorders is None:
        return (), 0
    values = sorted(
        [
            text
            for item in recorders.iter()
            if item is not recorders and (text := (item.text or "").strip())
        ],
        key=lambda item: (item.casefold(), item),
    )
    _reject_duplicate_strings(values, "recorder")
    return tuple(values[:MAX_METADATA_RECORDERS]), max(0, len(values) - MAX_METADATA_RECORDERS)


def _common_module_execution(properties: ET.Element) -> CommonModuleExecution:
    return CommonModuleExecution(
        global_=_optional_bool(properties, "Global"),
        client_managed_application=_optional_bool(properties, "ClientManagedApplication"),
        server=_optional_bool(properties, "Server"),
        external_connection=_optional_bool(properties, "ExternalConnection"),
        client_ordinary_application=_optional_bool(properties, "ClientOrdinaryApplication"),
        server_call=_optional_bool(properties, "ServerCall"),
        privileged=_optional_bool(properties, "Privileged"),
        return_values_reuse=_optional_text(properties, "ReturnValuesReuse"),
    )


def _type_summary(properties: ET.Element) -> str | None:
    type_element = _first_child(properties, "Type")
    if type_element is None:
        return None
    leaves: list[str] = []
    omitted = False
    for item in type_element.iter():
        if item is type_element or list(item):
            continue
        value = (item.text or "").strip()
        if not value:
            continue
        if len(leaves) >= _TYPE_LEAF_LIMIT:
            omitted = True
            break
        leaves.append(f"{_local_name(item.tag)}={value[:80]}")
    if not leaves:
        return None
    raw = "; ".join(leaves)
    marker = _TYPE_TRUNCATION_MARKER if omitted or len(raw) > MAX_TYPE_SUMMARY_CHARS else ""
    if marker:
        return raw[: MAX_TYPE_SUMMARY_CHARS - len(marker)] + marker
    return raw


def _required_child(parent: ET.Element, name: str) -> ET.Element:
    child = _first_child(parent, name)
    if child is None:
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.MALFORMED_SOURCE,
            f"metadata source is missing required {name} element",
        )
    return child


def _first_child(parent: ET.Element, name: str) -> ET.Element | None:
    return next((item for item in list(parent) if _local_name(item.tag) == name), None)


def _required_text(parent: ET.Element, name: str) -> str:
    value = _child_text(parent, name)
    if value is None:
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.MALFORMED_SOURCE,
            f"metadata source is missing required {name} value",
        )
    return value


def _optional_text(parent: ET.Element, name: str) -> str | None:
    return _child_text(parent, name)


def _child_text(parent: ET.Element, name: str) -> str | None:
    child = _first_child(parent, name)
    if child is None:
        return None
    value = (child.text or "").strip()
    return value or None


def _optional_bool(parent: ET.Element, name: str) -> bool | None:
    value = _child_text(parent, name)
    if value is None:
        return None
    normalized = value.casefold()
    if normalized == "true":
        return True
    if normalized == "false":
        return False
    raise MetadataInspectionError(
        MetadataInspectionFailureKind.MALFORMED_SOURCE,
        f"metadata boolean property {name} has invalid value",
    )


def _reject_duplicate_names(values: Sequence[object], label: str) -> None:
    names = [getattr(item, "name", None) for item in values]
    if any(not isinstance(item, str) for item in names):
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.MALFORMED_SOURCE,
            f"{label} metadata does not expose stable names",
        )
    _reject_duplicate_strings([item for item in names if isinstance(item, str)], label)


def _reject_duplicate_strings(values: Sequence[str], label: str) -> None:
    normalized = [item.casefold() for item in values]
    if len(normalized) != len(set(normalized)):
        raise MetadataInspectionError(
            MetadataInspectionFailureKind.AMBIGUOUS,
            f"metadata source contains duplicate {label} names",
        )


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


__all__ = ["inspect_metadata_source"]
