from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from tools.onec import ConfigurationTarget, SourcePath

from .effective_configuration import ExistingExtensionInput
from .form_extension_policy import (
    FormExtensionPolicyError,
    assess_base_form_representation,
    assess_form_extension_representation,
)

_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


@dataclass(frozen=True, slots=True)
class ExtensionFormTargetBinding:
    target: ConfigurationTarget
    form_name: str
    base_representation_sha256: str
    base_parent_uuid: str
    base_form_uuid: str

    def __post_init__(self) -> None:
        if self.target.child_path or self.target.object_type not in {"Catalog", "Document"}:
            raise ValueError("extension form binding requires one top-level Catalog/Document")
        if not _identifier(self.form_name):
            raise ValueError("extension form binding form_name must be a portable 1C identifier")
        _sha256(self.base_representation_sha256, "base_representation_sha256")
        _uuid(self.base_parent_uuid, "base_parent_uuid")
        _uuid(self.base_form_uuid, "base_form_uuid")

    @property
    def identity_sha256(self) -> str:
        encoded = json.dumps(
            {
                "target": {
                    "object_type": self.target.object_type,
                    "name": self.target.name,
                    "child_path": list(self.target.child_path),
                },
                "form_name": self.form_name,
                "base_representation_sha256": self.base_representation_sha256,
                "base_parent_uuid": self.base_parent_uuid,
                "base_form_uuid": self.base_form_uuid,
            },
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
            "form_name": self.form_name,
            "base_representation_sha256": self.base_representation_sha256,
            "base_parent_uuid": self.base_parent_uuid,
            "base_form_uuid": self.base_form_uuid,
            "identity_sha256": self.identity_sha256,
        }


@dataclass(frozen=True, slots=True)
class ExtensionFormTargetAssessment:
    supported: bool
    reason: str
    binding: ExtensionFormTargetBinding | None = None
    representation_present: bool = False
    direct_fallback_safe: bool = True


def assess_extension_form_target(
    base_root: Path,
    extension_root: Path,
    target: ConfigurationTarget,
    form_name: str,
    *,
    preexisting_extensions: tuple[ExistingExtensionInput, ...] = (),
) -> ExtensionFormTargetAssessment:
    """Authorize one managed-form target without trusting model-authored XML or generated UUIDs."""

    conflict = _preexisting_form_conflict(target, form_name, preexisting_extensions)
    if conflict is not None:
        return ExtensionFormTargetAssessment(
            False,
            f"pre-existing extension '{conflict}' already affects the requested managed form",
            direct_fallback_safe=False,
        )
    try:
        base = assess_base_form_representation(base_root, target, form_name)
    except FormExtensionPolicyError as exc:
        return ExtensionFormTargetAssessment(
            False,
            f"logical-base managed-form identity is unavailable or invalid: {exc}",
            direct_fallback_safe=exc.direct_fallback_safe,
        )
    binding = ExtensionFormTargetBinding(
        target,
        form_name,
        base.representation_sha256,
        base.parent_uuid,
        base.form_uuid,
    )
    module_source = _form_module_source(target, form_name)
    try:
        adopted = assess_form_extension_representation(base_root, extension_root, module_source)
    except FormExtensionPolicyError as exc:
        if exc.direct_fallback_safe:
            return ExtensionFormTargetAssessment(
                True,
                "authoritative base managed form is eligible for pinned task-extension adoption",
                binding,
                False,
                True,
            )
        return ExtensionFormTargetAssessment(
            False,
            f"task-extension managed-form representation is invalid: {exc}",
            direct_fallback_safe=False,
        )
    if (
        adopted.base_representation_sha256 != binding.base_representation_sha256
        or adopted.base_form_uuid != binding.base_form_uuid
    ):
        return ExtensionFormTargetAssessment(
            False,
            "adopted managed-form evidence disagrees with the authoritative base identity",
            direct_fallback_safe=False,
        )
    return ExtensionFormTargetAssessment(
        True,
        "managed form has a repository-attested adopted task-extension representation",
        binding,
        True,
        True,
    )


def assert_materialized_form_binding(
    binding: ExtensionFormTargetBinding,
    *,
    base_representation_sha256: str,
    base_form_uuid: str,
) -> None:
    if (
        binding.base_representation_sha256 != base_representation_sha256
        or binding.base_form_uuid != base_form_uuid
    ):
        raise FormExtensionPolicyError(
            "materialized managed form no longer matches its durable logical-base binding"
        )


def _preexisting_form_conflict(
    target: ConfigurationTarget,
    form_name: str,
    extensions: tuple[ExistingExtensionInput, ...],
) -> str | None:
    if target.child_path or target.object_type not in {"Catalog", "Document"}:
        return None
    directory = "Catalogs" if target.object_type == "Catalog" else "Documents"
    relatives = (
        Path(directory, target.name, "Forms", f"{form_name}.xml"),
        Path(directory, target.name, "Forms", form_name, "Ext", "Form.xml"),
        Path(directory, target.name, "Forms", form_name, "Ext", "Form", "Module.bsl"),
    )
    for extension in extensions:
        for relative in relatives:
            candidate = Path(os.path.abspath(extension.source_root)) / relative
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                return extension.name
            if (
                stat.S_ISLNK(info.st_mode)
                or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
                or stat.S_ISREG(info.st_mode)
            ):
                return extension.name
    return None


def _form_module_source(target: ConfigurationTarget, form_name: str) -> SourcePath:
    directory = "Catalogs" if target.object_type == "Catalog" else "Documents"
    return SourcePath(
        f"{directory}/{target.name}/Forms/{form_name}/Ext/Form/Module.bsl"
    )


def _identifier(value: str) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 128
        and (value[0] == "_" or value[0].isalpha())
        and all(char == "_" or char.isalpha() or char.isdigit() for char in value[1:])
    )


def _sha256(value: str, label: str) -> str:
    digest = value.casefold()
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError(f"{label} must be SHA-256")
    return digest


def _uuid(value: str, label: str) -> str:
    raw = value.strip().casefold()
    try:
        normalized = str(UUID(raw))
    except ValueError:
        raise ValueError(f"{label} must be a UUID") from None
    if raw != normalized:
        raise ValueError(f"{label} must use canonical UUID syntax")
    return normalized


__all__ = [
    "ExtensionFormTargetAssessment",
    "ExtensionFormTargetBinding",
    "assert_materialized_form_binding",
    "assess_extension_form_target",
]
