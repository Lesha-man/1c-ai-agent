from __future__ import annotations

import hashlib
import os
import stat
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath
from time import perf_counter

from integrations.onec_cli.process import ProcessRequest, ProcessRunner, ProcessStartupError
from tools.metadata import (
    AddAttributeRequest,
    AddTabularSectionAttributeRequest,
    MetadataAttestationResult,
    MetadataAttributeAttestation,
    MetadataAttributeType,
    MetadataCapability,
    MetadataCapabilityManifest,
    MetadataEditReceipt,
    MetadataEditResult,
    MetadataFailure,
    MetadataFailureKind,
    MetadataMutationRequest,
    MetadataOperationName,
    MetadataScalarKind,
    MetadataToolProvenance,
    metadata_root_source_path,
)
from tools.onec import (
    DEFAULT_CONTROLS,
    Diagnostic,
    MutationState,
    OperationControls,
    OperationStatus,
    Retryability,
)
from tools.workspace import WorkspacePath

from .catalog import PINNED_REVISION, UPSTREAM_REPOSITORY, SkillCatalog

_SUPPORTED_OBJECT_DIRS = {
    "Catalog": "Catalogs",
    "Document": "Documents",
}
_SUPPORTED_SCALARS = (
    MetadataScalarKind.STRING,
    MetadataScalarKind.NUMBER,
    MetadataScalarKind.BOOLEAN,
)
_META_EDIT_SKILL = "meta-edit"
_META_EDIT_SCRIPT = "scripts/meta-edit.ps1"
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class PinnedMetadataEditor:
    """Typed metadata editor backed only by pinned cc-1c-skills meta-edit primitives."""

    def __init__(
        self,
        source_root: Path,
        materialized_skills: Path,
        runner: ProcessRunner,
        *,
        powershell_executable: Path = Path("powershell.exe"),
    ) -> None:
        self._source_root = Path(os.path.abspath(os.fspath(source_root)))
        if not _real_directory(self._source_root):
            raise ValueError("metadata source_root must be an existing real directory")
        self._runner = runner
        self._powershell_executable = powershell_executable

        catalog = SkillCatalog(materialized_skills)
        loaded = catalog.load(
            _META_EDIT_SKILL,
            resources=(_META_EDIT_SCRIPT,),
            max_context_bytes=512 * 1024,
        )
        resource = loaded.resources[0]
        skill_dir = PurePosixPath(loaded.descriptor.source_path).parent
        self._script = catalog.root.joinpath(
            *skill_dir.parts,
            *PurePosixPath(resource.path).parts,
        )
        try:
            script_info = self._script.lstat()
        except OSError as exc:
            raise ValueError(f"pinned metadata editor script cannot be inspected: {exc}") from exc
        if _link_like(script_info) or not stat.S_ISREG(script_info.st_mode):
            raise ValueError("pinned metadata editor script must be a real regular file")
        self._script_identity = (script_info.st_dev, script_info.st_ino, script_info.st_size)
        self._provenance = MetadataToolProvenance(
            repository=UPSTREAM_REPOSITORY,
            revision=PINNED_REVISION,
            skill_id=_META_EDIT_SKILL,
            script_path=(skill_dir / resource.path).as_posix(),
            script_sha256=resource.sha256,
        )
        integrity_error = self._script_integrity_error()
        if integrity_error is not None:
            raise ValueError(integrity_error)

    def capabilities(self) -> MetadataCapabilityManifest:
        integrity_error = self._script_integrity_error()
        available = integrity_error is None
        return MetadataCapabilityManifest(
            tuple(
                MetadataCapability(
                    operation,
                    available,
                    tuple(_SUPPORTED_OBJECT_DIRS) if available else (),
                    _SUPPORTED_SCALARS if available else (),
                    provenance=self._provenance if available else None,
                    unavailable_reason=integrity_error,
                )
                for operation in (
                    MetadataOperationName.ADD_ATTRIBUTE,
                    MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE,
                )
            )
        )

    async def add_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataEditResult:
        return await self._edit(request, controls)

    async def add_tabular_section_attribute(
        self,
        request: AddTabularSectionAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataEditResult:
        return await self._edit(request, controls)

    async def attest_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataAttestationResult:
        return await self._attest(request, controls)

    async def attest_tabular_section_attribute(
        self,
        request: AddTabularSectionAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataAttestationResult:
        return await self._attest(request, controls)

    async def _edit(
        self,
        request: MetadataMutationRequest,
        controls: OperationControls,
    ) -> MetadataEditResult:
        started_at = perf_counter()
        operation, upstream_operation, upstream_value, tabular_section = _request_spec(request)
        invalid = _request_scope_error(request)
        if invalid is not None:
            return _failure(
                request, operation, started_at, MetadataFailureKind.INVALID_REQUEST, invalid
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.CANCELLED,
                "metadata edit cancelled before source inspection",
                status=OperationStatus.CANCELLED,
            )

        relative = metadata_root_source_path(request.target)
        path = self._safe_source_path(relative)
        if path is None or not path.is_file():
            return _failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.TARGET_NOT_FOUND,
                f"metadata source object not found: {relative.value}",
            )
        try:
            before = path.read_bytes()
        except OSError as exc:
            return _failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                f"cannot read metadata source before edit: {exc}",
            )

        preflight = _inspect_source(before, request)
        if preflight is not None:
            kind, message = preflight
            return _failure(request, operation, started_at, kind, message)
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.CANCELLED,
                "metadata edit cancelled after source preflight",
                status=OperationStatus.CANCELLED,
            )
        integrity_error = self._script_integrity_error()
        if integrity_error is not None:
            return _failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                integrity_error,
            )

        process_request = ProcessRequest(
            executable=self._powershell_executable,
            arguments=(
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(self._script),
                "-ObjectPath",
                str(path),
                "-Operation",
                upstream_operation,
                "-Value",
                upstream_value,
            ),
            cwd=self._script.parent,
        )
        try:
            outcome = await self._runner.run(process_request, controls)
        except ProcessStartupError as exc:
            return _failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.EDITOR_STARTUP,
                f"pinned metadata editor could not start: {exc}",
                retryability=Retryability.SAFE,
            )

        diagnostics = _process_diagnostics(outcome.stdout, outcome.stderr)
        if not outcome.termination_confirmed:
            return _failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.UNKNOWN_STATE,
                "metadata editor termination is unconfirmed; source mutation state is unknown",
                retryability=Retryability.AFTER_RECONCILIATION,
                status=OperationStatus.UNKNOWN,
                mutation_state=MutationState.UNKNOWN,
                diagnostics=diagnostics,
            )

        try:
            after = path.read_bytes()
        except OSError as exc:
            return _failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.UNKNOWN_STATE,
                f"cannot attest metadata source after editor execution: {exc}",
                retryability=Retryability.AFTER_RECONCILIATION,
                status=OperationStatus.UNKNOWN,
                mutation_state=MutationState.UNKNOWN,
                diagnostics=diagnostics,
            )
        before_sha = hashlib.sha256(before).hexdigest()
        after_sha = hashlib.sha256(after).hexdigest()
        mutation_state = (
            MutationState.MUTATED if before_sha != after_sha else MutationState.NOT_MUTATED
        )

        if outcome.cancelled:
            return _failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.CANCELLED,
                "metadata editor was cancelled",
                status=OperationStatus.CANCELLED,
                mutation_state=mutation_state,
                diagnostics=diagnostics,
            )
        if outcome.timed_out:
            return _failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.TIMEOUT,
                "metadata editor exceeded its operation time bound",
                retryability=(
                    Retryability.AFTER_RECONCILIATION
                    if mutation_state is MutationState.MUTATED
                    else Retryability.SAFE
                ),
                mutation_state=mutation_state,
                diagnostics=diagnostics,
            )
        if not outcome.started or outcome.exit_code != 0:
            process_kind = _failed_process_kind(outcome.stdout, outcome.stderr)
            message = (
                "pinned metadata editor structural validation failed"
                if process_kind is MetadataFailureKind.SOURCE_VALIDATION
                else f"pinned metadata editor failed with exit code {outcome.exit_code}"
            )
            return _failure(
                request,
                operation,
                started_at,
                process_kind,
                message,
                mutation_state=mutation_state,
                diagnostics=diagnostics,
            )
        if mutation_state is not MutationState.MUTATED:
            return _failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.EDITOR_FAILED,
                "pinned metadata editor reported success without a material source change",
                diagnostics=diagnostics,
            )

        postflight = _verify_requested_attribute(after, request)
        if postflight is not None:
            return _failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                postflight,
                mutation_state=MutationState.MUTATED,
                diagnostics=diagnostics,
            )
        delta_error = _only_requested_attribute_added(before, after, request)
        if delta_error is not None:
            return _failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                delta_error,
                mutation_state=MutationState.MUTATED,
                diagnostics=diagnostics,
            )

        return MetadataEditResult(
            operation,
            OperationStatus.SUCCEEDED,
            max(0.0, perf_counter() - started_at),
            request,
            receipt=MetadataEditReceipt(
                request.target,
                request.attribute,
                relative,
                before_sha,
                after_sha,
                self._provenance,
                tabular_section=tabular_section,
            ),
            diagnostics=diagnostics,
        )

    async def _attest(
        self,
        request: MetadataMutationRequest,
        controls: OperationControls,
    ) -> MetadataAttestationResult:
        started_at = perf_counter()
        operation, _, _, tabular_section = _request_spec(request)
        invalid = _request_scope_error(request)
        if invalid is not None:
            return _attestation_failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.INVALID_REQUEST,
                invalid,
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _attestation_failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.CANCELLED,
                "metadata attestation cancelled before source inspection",
                status=OperationStatus.CANCELLED,
            )
        integrity_error = self._script_integrity_error()
        if integrity_error is not None:
            return _attestation_failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                integrity_error,
            )
        relative = metadata_root_source_path(request.target)
        path = self._safe_source_path(relative)
        if path is None or not path.is_file():
            return _attestation_failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.TARGET_NOT_FOUND,
                f"metadata source object not found: {relative.value}",
            )
        try:
            source = path.read_bytes()
        except OSError as exc:
            return _attestation_failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                f"cannot read metadata source for attestation: {exc}",
            )
        identity_error = _target_identity_error(source, request)
        if identity_error is not None:
            return _attestation_failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                identity_error,
            )
        semantic_error = _verify_requested_attribute(source, request)
        if semantic_error is not None:
            return _attestation_failure(
                request,
                operation,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                semantic_error,
            )
        return MetadataAttestationResult(
            operation,
            OperationStatus.SUCCEEDED,
            max(0.0, perf_counter() - started_at),
            request,
            attestation=MetadataAttributeAttestation(
                request.target,
                request.attribute,
                relative,
                hashlib.sha256(source).hexdigest(),
                self._provenance.attestation_id,
                tabular_section=tabular_section,
            ),
        )

    def _script_integrity_error(self) -> str | None:
        try:
            info = self._script.lstat()
            data = self._script.read_bytes()
        except OSError as exc:
            return f"pinned metadata editor script cannot be re-attested: {exc}"
        if _link_like(info) or not stat.S_ISREG(info.st_mode):
            return "pinned metadata editor script is no longer a real regular file"
        identity = (info.st_dev, info.st_ino, info.st_size)
        if identity != self._script_identity:
            return "pinned metadata editor script file identity changed after materialization"
        digest = hashlib.sha256(data).hexdigest()
        if digest != self._provenance.script_sha256:
            return "pinned metadata editor script bytes no longer match the attested SHA-256"
        return None

    def _safe_source_path(self, relative: WorkspacePath) -> Path | None:
        if not _real_directory(self._source_root):
            return None
        current = self._source_root
        for index, part in enumerate(relative.parts):
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                return current if index == len(relative.parts) - 1 else None
            except OSError:
                return None
            if _link_like(info):
                return None
            if index < len(relative.parts) - 1 and not stat.S_ISDIR(info.st_mode):
                return None
        return current


def _request_spec(
    request: MetadataMutationRequest,
) -> tuple[MetadataOperationName, str, str, str | None]:
    if isinstance(request, AddTabularSectionAttributeRequest):
        return (
            MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE,
            "add-ts-attribute",
            request.upstream_value,
            request.tabular_section,
        )
    return (
        MetadataOperationName.ADD_ATTRIBUTE,
        "add-attribute",
        request.attribute.upstream_value,
        None,
    )


def _request_scope_error(request: MetadataMutationRequest) -> str | None:
    if request.target.object_type not in _SUPPORTED_OBJECT_DIRS:
        return f"unsupported metadata object type: {request.target.object_type}"
    if request.attribute.value_type.kind not in _SUPPORTED_SCALARS:
        return f"unsupported metadata scalar type: {request.attribute.value_type.kind.value}"
    return None


def _inspect_source(
    source: bytes,
    request: MetadataMutationRequest,
) -> tuple[MetadataFailureKind, str] | None:
    identity_error = _target_identity_error(source, request)
    if identity_error is not None:
        return MetadataFailureKind.SOURCE_VALIDATION, identity_error
    root = _parse_xml(source)
    if root is None:
        return (
            MetadataFailureKind.SOURCE_VALIDATION,
            "metadata source contains unsafe XML declarations",
        )
    object_element = _find_object(root, request.target.object_type)
    assert object_element is not None
    parent = _attribute_parent(object_element, request)
    if parent is None:
        return (
            MetadataFailureKind.TARGET_NOT_FOUND,
            f"metadata tabular section not found: {_tabular_section_name(request)}",
        )
    wanted = request.attribute.name.casefold()
    for attribute in parent:
        if _local_name(attribute.tag) != "Attribute":
            continue
        name = _child_text(_first_child(attribute, "Properties"), "Name")
        if name is not None and name.casefold() == wanted:
            return (
                MetadataFailureKind.DUPLICATE_ATTRIBUTE,
                f"metadata attribute already exists: {name}",
            )
    return None


def _target_identity_error(source: bytes, request: MetadataMutationRequest) -> str | None:
    root = _parse_xml(source)
    if root is None:
        return "metadata source is not valid safe XML"
    object_element = _find_object(root, request.target.object_type)
    if object_element is None:
        return f"metadata source does not contain {request.target.object_type}"
    object_name = _child_text(_first_child(object_element, "Properties"), "Name")
    if object_name != request.target.name:
        return f"metadata source object name {object_name!r} does not match {request.target.name!r}"
    return None


def _verify_requested_attribute(
    source: bytes,
    request: MetadataMutationRequest,
) -> str | None:
    root = _parse_xml(source)
    if root is None:
        return "metadata editor produced invalid or unsafe XML"
    object_element = _find_object(root, request.target.object_type)
    if object_element is None:
        return "metadata editor removed the target object"
    object_name = _child_text(_first_child(object_element, "Properties"), "Name")
    if object_name != request.target.name:
        return "metadata editor changed the target object identity"
    parent = _attribute_parent(object_element, request)
    if parent is None:
        return "metadata editor removed the requested tabular section"
    matches: list[ET.Element | None] = []
    for attribute in parent:
        if _local_name(attribute.tag) != "Attribute":
            continue
        properties = _first_child(attribute, "Properties")
        name = _child_text(properties, "Name")
        if name is not None and name.casefold() == request.attribute.name.casefold():
            matches.append(properties)
    if len(matches) != 1:
        return "metadata editor did not produce exactly one requested attribute"
    if not _type_matches(matches[0], request.attribute.value_type):
        return "metadata editor produced an attribute with a different semantic type"
    return None


def _only_requested_attribute_added(
    before: bytes,
    after: bytes,
    request: MetadataMutationRequest,
) -> str | None:
    before_root = _parse_xml(before)
    after_root = _parse_xml(after)
    if before_root is None or after_root is None:
        return "metadata source cannot be compared as valid safe XML"
    before_object = _find_object(before_root, request.target.object_type)
    after_object = _find_object(after_root, request.target.object_type)
    if before_object is None or after_object is None:
        return "metadata source lost the exact target object during structural comparison"
    before_parent = _attribute_parent(before_object, request)
    after_parent = _attribute_parent(after_object, request)
    if before_parent is None or after_parent is None:
        return "metadata structural comparison lost the requested attribute container"
    wanted = request.attribute.name.casefold()
    matches = [
        item
        for item in after_parent
        if _local_name(item.tag) == "Attribute"
        and (_child_text(_first_child(item, "Properties"), "Name") or "").casefold() == wanted
    ]
    if len(matches) != 1:
        return "metadata structural comparison cannot isolate exactly one requested attribute"
    after_parent.remove(matches[0])
    if _semantic_tree(before_root) != _semantic_tree(after_root):
        return "metadata editor changed existing metadata outside the requested attribute addition"
    return None


def _attribute_parent(
    object_element: ET.Element,
    request: MetadataMutationRequest,
) -> ET.Element | None:
    child_objects = _first_child(object_element, "ChildObjects")
    if child_objects is None:
        return None
    if isinstance(request, AddAttributeRequest):
        return child_objects
    wanted = request.tabular_section.casefold()
    matches = []
    for item in child_objects:
        if _local_name(item.tag) != "TabularSection":
            continue
        name = _child_text(_first_child(item, "Properties"), "Name")
        if name is not None and name.casefold() == wanted:
            matches.append(item)
    if len(matches) != 1:
        return None
    return _first_child(matches[0], "ChildObjects")


def _tabular_section_name(request: MetadataMutationRequest) -> str:
    return request.tabular_section if isinstance(request, AddTabularSectionAttributeRequest) else ""


def _parse_xml(source: bytes) -> ET.Element | None:
    upper = source.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        return None
    try:
        return ET.fromstring(source)
    except ET.ParseError:
        return None


def _semantic_tree(element: ET.Element) -> tuple[object, ...]:
    attributes = tuple(sorted((key, value) for key, value in element.attrib.items()))
    text = (element.text or "").strip()
    tail = (element.tail or "").strip()
    children = tuple(_semantic_tree(child) for child in element)
    return (element.tag, attributes, text, tail, children)


def _type_matches(properties: ET.Element | None, expected: MetadataAttributeType) -> bool:
    type_element = _first_child(properties, "Type")
    if type_element is None:
        return False
    type_values = {
        (element.text or "").strip().casefold().split(":")[-1]
        for element in type_element.iter()
        if _local_name(element.tag) == "Type" and (element.text or "").strip()
    }
    length = _descendant_int(type_element, "Length")
    digits = _descendant_int(type_element, "Digits")
    fraction = _descendant_int(type_element, "FractionDigits")
    if expected.kind is MetadataScalarKind.STRING:
        return (
            type_values == {"string"}
            and expected.string_length is not None
            and length == expected.string_length
            and digits is None
            and fraction is None
        )
    if expected.kind is MetadataScalarKind.NUMBER:
        return (
            type_values == {"decimal"}
            and length is None
            and digits == expected.number_digits
            and fraction == expected.number_fraction_digits
        )
    return type_values == {"boolean"} and length is None and digits is None and fraction is None


def _find_object(root: ET.Element, object_type: str) -> ET.Element | None:
    if _local_name(root.tag) == object_type:
        return root
    return next((item for item in root.iter() if _local_name(item.tag) == object_type), None)


def _first_child(element: ET.Element | None, local_name: str) -> ET.Element | None:
    if element is None:
        return None
    return next((item for item in element if _local_name(item.tag) == local_name), None)


def _child_text(element: ET.Element | None, local_name: str) -> str | None:
    child = _first_child(element, local_name)
    if child is None:
        return None
    value = (child.text or "").strip()
    return value or None


def _descendant_int(element: ET.Element, local_name: str) -> int | None:
    child = next((item for item in element.iter() if _local_name(item.tag) == local_name), None)
    if child is None:
        return None
    try:
        return int((child.text or "").strip())
    except ValueError:
        return None


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _process_diagnostics(stdout: str, stderr: str) -> tuple[Diagnostic, ...]:
    raw = "\n".join(value for value in (stdout.strip(), stderr.strip()) if value)
    if not raw:
        return ()
    return (
        Diagnostic.bounded(
            "CC1C_META_EDIT",
            "pinned cc-1c-skills meta-edit process output",
            raw,
        ),
    )


def _failed_process_kind(stdout: str, stderr: str) -> MetadataFailureKind:
    combined = f"{stdout}\n{stderr}".casefold()
    if "validat" in combined or "проверк" in combined:
        return MetadataFailureKind.SOURCE_VALIDATION
    return MetadataFailureKind.EDITOR_FAILED


def _failure(
    request: MetadataMutationRequest,
    operation: MetadataOperationName,
    started_at: float,
    kind: MetadataFailureKind,
    message: str,
    *,
    retryability: Retryability = Retryability.NEVER,
    status: OperationStatus = OperationStatus.FAILED,
    mutation_state: MutationState = MutationState.NOT_MUTATED,
    diagnostics: tuple[Diagnostic, ...] = (),
) -> MetadataEditResult:
    return MetadataEditResult(
        operation,
        status,
        max(0.0, perf_counter() - started_at),
        request,
        diagnostics=diagnostics,
        failure=MetadataFailure(kind, message[:4096], retryability, mutation_state),
    )


def _attestation_failure(
    request: MetadataMutationRequest,
    operation: MetadataOperationName,
    started_at: float,
    kind: MetadataFailureKind,
    message: str,
    *,
    retryability: Retryability = Retryability.NEVER,
    status: OperationStatus = OperationStatus.FAILED,
    diagnostics: tuple[Diagnostic, ...] = (),
) -> MetadataAttestationResult:
    return MetadataAttestationResult(
        operation,
        status,
        max(0.0, perf_counter() - started_at),
        request,
        diagnostics=diagnostics,
        failure=MetadataFailure(kind, message[:4096], retryability, MutationState.NOT_MUTATED),
    )


def _real_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not _link_like(info)


def _link_like(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    )


__all__ = ["PinnedMetadataEditor"]
