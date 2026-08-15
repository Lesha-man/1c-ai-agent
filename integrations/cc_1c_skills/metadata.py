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
    MetadataAttestationResult,
    MetadataAttributeAttestation,
    MetadataAttributeType,
    MetadataCapability,
    MetadataCapabilityManifest,
    MetadataEditReceipt,
    MetadataEditResult,
    MetadataFailure,
    MetadataFailureKind,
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


class PinnedMetadataEditor:
    """Typed metadata editor backed only by the pinned cc-1c-skills meta-edit operation."""

    def __init__(
        self,
        source_root: Path,
        materialized_skills: Path,
        runner: ProcessRunner,
        *,
        powershell_executable: Path = Path("powershell.exe"),
    ) -> None:
        self._source_root = Path(os.path.abspath(os.fspath(source_root)))
        if not self._source_root.is_dir():
            raise ValueError("metadata source_root must be an existing directory")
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
        self._script = catalog.root.joinpath(*skill_dir.parts, *PurePosixPath(resource.path).parts)
        try:
            script_info = self._script.lstat()
        except OSError as exc:
            raise ValueError(f"pinned metadata editor script cannot be inspected: {exc}") from exc
        if stat.S_ISLNK(script_info.st_mode) or not stat.S_ISREG(script_info.st_mode):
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
            (
                MetadataCapability(
                    MetadataOperationName.ADD_ATTRIBUTE,
                    available,
                    tuple(_SUPPORTED_OBJECT_DIRS) if available else (),
                    _SUPPORTED_SCALARS if available else (),
                    provenance=self._provenance if available else None,
                    unavailable_reason=integrity_error,
                ),
            )
        )

    async def add_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataEditResult:
        started_at = perf_counter()
        invalid = _request_scope_error(request)
        if invalid is not None:
            return _failure(
                request,
                started_at,
                MetadataFailureKind.INVALID_REQUEST,
                invalid,
                Retryability.NEVER,
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _failure(
                request,
                started_at,
                MetadataFailureKind.CANCELLED,
                "metadata edit cancelled before source inspection",
                Retryability.NEVER,
                status=OperationStatus.CANCELLED,
            )

        relative = metadata_root_source_path(request.target)
        path = self._safe_source_path(relative)
        if path is None or not path.is_file():
            return _failure(
                request,
                started_at,
                MetadataFailureKind.TARGET_NOT_FOUND,
                f"metadata source object not found: {relative.value}",
                Retryability.NEVER,
            )
        try:
            before = path.read_bytes()
        except OSError as exc:
            return _failure(
                request,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                f"cannot read metadata source before edit: {exc}",
                Retryability.NEVER,
            )

        preflight = _inspect_source(before, request)
        if preflight is not None:
            kind, message = preflight
            return _failure(request, started_at, kind, message, Retryability.NEVER)
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _failure(
                request,
                started_at,
                MetadataFailureKind.CANCELLED,
                "metadata edit cancelled after source preflight",
                Retryability.NEVER,
                status=OperationStatus.CANCELLED,
            )
        integrity_error = self._script_integrity_error()
        if integrity_error is not None:
            return _failure(
                request,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                integrity_error,
                Retryability.NEVER,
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
                "add-attribute",
                "-Value",
                request.attribute.upstream_value,
            ),
            cwd=self._script.parent,
        )
        try:
            outcome = await self._runner.run(process_request, controls)
        except ProcessStartupError as exc:
            return _failure(
                request,
                started_at,
                MetadataFailureKind.EDITOR_STARTUP,
                f"pinned metadata editor could not start: {exc}",
                Retryability.SAFE,
            )

        diagnostics = _process_diagnostics(outcome.stdout, outcome.stderr)
        if not outcome.termination_confirmed:
            return _failure(
                request,
                started_at,
                MetadataFailureKind.UNKNOWN_STATE,
                "metadata editor termination is unconfirmed; source mutation state is unknown",
                Retryability.AFTER_RECONCILIATION,
                status=OperationStatus.UNKNOWN,
                mutation_state=MutationState.UNKNOWN,
                diagnostics=diagnostics,
            )

        try:
            after = path.read_bytes()
        except OSError as exc:
            return _failure(
                request,
                started_at,
                MetadataFailureKind.UNKNOWN_STATE,
                f"cannot attest metadata source after editor execution: {exc}",
                Retryability.AFTER_RECONCILIATION,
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
                started_at,
                MetadataFailureKind.CANCELLED,
                "metadata editor was cancelled",
                Retryability.NEVER,
                status=OperationStatus.CANCELLED,
                mutation_state=mutation_state,
                diagnostics=diagnostics,
            )
        if outcome.timed_out:
            return _failure(
                request,
                started_at,
                MetadataFailureKind.TIMEOUT,
                "metadata editor exceeded its operation time bound",
                (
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
                started_at,
                process_kind,
                message,
                Retryability.NEVER,
                mutation_state=mutation_state,
                diagnostics=diagnostics,
            )
        if mutation_state is not MutationState.MUTATED:
            return _failure(
                request,
                started_at,
                MetadataFailureKind.EDITOR_FAILED,
                "pinned metadata editor reported success without a material source change",
                Retryability.NEVER,
                diagnostics=diagnostics,
            )

        postflight = _verify_requested_attribute(after, request)
        if postflight is not None:
            return _failure(
                request,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                postflight,
                Retryability.NEVER,
                mutation_state=MutationState.MUTATED,
                diagnostics=diagnostics,
            )
        delta_error = _only_requested_attribute_added(before, after, request)
        if delta_error is not None:
            return _failure(
                request,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                delta_error,
                Retryability.NEVER,
                mutation_state=MutationState.MUTATED,
                diagnostics=diagnostics,
            )

        return MetadataEditResult(
            MetadataOperationName.ADD_ATTRIBUTE,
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
            ),
            diagnostics=diagnostics,
        )

    async def attest_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> MetadataAttestationResult:
        started_at = perf_counter()
        invalid = _request_scope_error(request)
        if invalid is not None:
            return _attestation_failure(
                request,
                started_at,
                MetadataFailureKind.INVALID_REQUEST,
                invalid,
                Retryability.NEVER,
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _attestation_failure(
                request,
                started_at,
                MetadataFailureKind.CANCELLED,
                "metadata attestation cancelled before source inspection",
                Retryability.NEVER,
                status=OperationStatus.CANCELLED,
            )
        integrity_error = self._script_integrity_error()
        if integrity_error is not None:
            return _attestation_failure(
                request,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                integrity_error,
                Retryability.NEVER,
            )
        relative = metadata_root_source_path(request.target)
        path = self._safe_source_path(relative)
        if path is None or not path.is_file():
            return _attestation_failure(
                request,
                started_at,
                MetadataFailureKind.TARGET_NOT_FOUND,
                f"metadata source object not found: {relative.value}",
                Retryability.NEVER,
            )
        try:
            source = path.read_bytes()
        except OSError as exc:
            return _attestation_failure(
                request,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                f"cannot read metadata source for attestation: {exc}",
                Retryability.NEVER,
            )
        identity_error = _target_identity_error(source, request)
        if identity_error is not None:
            return _attestation_failure(
                request,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                identity_error,
                Retryability.NEVER,
            )
        semantic_error = _verify_requested_attribute(source, request)
        if semantic_error is not None:
            return _attestation_failure(
                request,
                started_at,
                MetadataFailureKind.SOURCE_VALIDATION,
                semantic_error,
                Retryability.NEVER,
            )
        return MetadataAttestationResult(
            MetadataOperationName.ADD_ATTRIBUTE,
            OperationStatus.SUCCEEDED,
            max(0.0, perf_counter() - started_at),
            request,
            attestation=MetadataAttributeAttestation(
                request.target,
                request.attribute,
                relative,
                hashlib.sha256(source).hexdigest(),
                self._provenance.attestation_id,
            ),
        )

    def _script_integrity_error(self) -> str | None:
        try:
            info = self._script.lstat()
            data = self._script.read_bytes()
        except OSError as exc:
            return f"pinned metadata editor script cannot be re-attested: {exc}"
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return "pinned metadata editor script is no longer a real regular file"
        identity = (info.st_dev, info.st_ino, info.st_size)
        if identity != self._script_identity:
            return "pinned metadata editor script file identity changed after materialization"
        digest = hashlib.sha256(data).hexdigest()
        if digest != self._provenance.script_sha256:
            return "pinned metadata editor script bytes no longer match the attested SHA-256"
        return None

    def _safe_source_path(self, relative: WorkspacePath) -> Path | None:
        target = self._source_root.joinpath(*relative.parts)
        try:
            resolved = target.resolve(strict=False)
            root = self._source_root.resolve(strict=True)
        except OSError:
            return None
        if resolved != root and root not in resolved.parents:
            return None
        current = root
        for part in relative.parts:
            current = current / part
            if current.exists() and current.is_symlink():
                return None
        return target


def _request_scope_error(request: AddAttributeRequest) -> str | None:
    if request.target.object_type not in _SUPPORTED_OBJECT_DIRS:
        return f"unsupported metadata object type: {request.target.object_type}"
    if request.attribute.value_type.kind not in _SUPPORTED_SCALARS:
        return f"unsupported metadata scalar type: {request.attribute.value_type.kind.value}"
    return None


def _inspect_source(
    source: bytes,
    request: AddAttributeRequest,
) -> tuple[MetadataFailureKind, str] | None:
    identity_error = _target_identity_error(source, request)
    if identity_error is not None:
        return MetadataFailureKind.SOURCE_VALIDATION, identity_error
    root = ET.fromstring(source)
    object_element = _find_object(root, request.target.object_type)
    assert object_element is not None
    wanted = request.attribute.name.casefold()
    for attribute in _top_level_attributes(object_element):
        name = _child_text(_first_child(attribute, "Properties"), "Name")
        if name is not None and name.casefold() == wanted:
            return (
                MetadataFailureKind.DUPLICATE_ATTRIBUTE,
                f"metadata attribute already exists: {name}",
            )
    return None


def _target_identity_error(source: bytes, request: AddAttributeRequest) -> str | None:
    try:
        root = ET.fromstring(source)
    except ET.ParseError as exc:
        return f"metadata source is not valid XML: {exc}"
    object_element = _find_object(root, request.target.object_type)
    if object_element is None:
        return f"metadata source does not contain {request.target.object_type}"
    object_name = _child_text(_first_child(object_element, "Properties"), "Name")
    if object_name != request.target.name:
        return f"metadata source object name {object_name!r} does not match {request.target.name!r}"
    return None


def _verify_requested_attribute(source: bytes, request: AddAttributeRequest) -> str | None:
    try:
        root = ET.fromstring(source)
    except ET.ParseError as exc:
        return f"metadata editor produced invalid XML: {exc}"
    object_element = _find_object(root, request.target.object_type)
    if object_element is None:
        return "metadata editor removed the target object"
    object_name = _child_text(_first_child(object_element, "Properties"), "Name")
    if object_name != request.target.name:
        return "metadata editor changed the target object identity"
    matches = []
    for attribute in _top_level_attributes(object_element):
        properties = _first_child(attribute, "Properties")
        name = _child_text(properties, "Name")
        if name is not None and name.casefold() == request.attribute.name.casefold():
            matches.append(properties)
    if len(matches) != 1:
        return "metadata editor did not produce exactly one requested top-level attribute"
    if not _type_matches(matches[0], request.attribute.value_type):
        return "metadata editor produced an attribute with a different semantic type"
    return None


def _only_requested_attribute_added(
    before: bytes,
    after: bytes,
    request: AddAttributeRequest,
) -> str | None:
    try:
        before_root = ET.fromstring(before)
        after_root = ET.fromstring(after)
    except ET.ParseError as exc:
        return f"metadata source cannot be compared structurally: {exc}"
    before_object = _find_object(before_root, request.target.object_type)
    after_object = _find_object(after_root, request.target.object_type)
    if before_object is None or after_object is None:
        return "metadata source lost the exact target object during structural comparison"
    after_children = _first_child(after_object, "ChildObjects")
    if after_children is None:
        return "metadata editor removed ChildObjects while adding the requested attribute"
    wanted = request.attribute.name.casefold()
    matches = [
        item
        for item in after_children
        if _local_name(item.tag) == "Attribute"
        and (_child_text(_first_child(item, "Properties"), "Name") or "").casefold() == wanted
    ]
    if len(matches) != 1:
        return "metadata structural comparison cannot isolate exactly one requested attribute"
    after_children.remove(matches[0])
    if _semantic_tree(before_root) != _semantic_tree(after_root):
        return "metadata editor changed existing metadata outside the requested attribute addition"
    return None


def _semantic_tree(element: ET.Element) -> tuple[object, ...]:
    attributes = tuple(sorted((key, value) for key, value in element.attrib.items()))
    text = (element.text or "").strip()
    tail = (element.tail or "").strip()
    children = tuple(_semantic_tree(child) for child in element)
    return (element.tag, attributes, text, tail, children)


def _top_level_attributes(object_element: ET.Element) -> tuple[ET.Element, ...]:
    child_objects = _first_child(object_element, "ChildObjects")
    if child_objects is None:
        return ()
    return tuple(item for item in child_objects if _local_name(item.tag) == "Attribute")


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
    return (
        type_values == {"boolean"}
        and length is None
        and digits is None
        and fraction is None
    )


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
    request: AddAttributeRequest,
    started_at: float,
    kind: MetadataFailureKind,
    message: str,
    retryability: Retryability,
    *,
    status: OperationStatus = OperationStatus.FAILED,
    mutation_state: MutationState = MutationState.NOT_MUTATED,
    diagnostics: tuple[Diagnostic, ...] = (),
) -> MetadataEditResult:
    return MetadataEditResult(
        MetadataOperationName.ADD_ATTRIBUTE,
        status,
        max(0.0, perf_counter() - started_at),
        request,
        diagnostics=diagnostics,
        failure=MetadataFailure(kind, message[:4096], retryability, mutation_state),
    )


def _attestation_failure(
    request: AddAttributeRequest,
    started_at: float,
    kind: MetadataFailureKind,
    message: str,
    retryability: Retryability,
    *,
    status: OperationStatus = OperationStatus.FAILED,
    diagnostics: tuple[Diagnostic, ...] = (),
) -> MetadataAttestationResult:
    return MetadataAttestationResult(
        MetadataOperationName.ADD_ATTRIBUTE,
        status,
        max(0.0, perf_counter() - started_at),
        request,
        diagnostics=diagnostics,
        failure=MetadataFailure(kind, message[:4096], retryability, MutationState.NOT_MUTATED),
    )


__all__ = ["PinnedMetadataEditor"]
