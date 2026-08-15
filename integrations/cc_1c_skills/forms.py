from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath
from time import perf_counter

from integrations.onec_cli.process import ProcessRequest, ProcessRunner, ProcessStartupError
from tools.forms import (
    AddBoundInputFieldRequest,
    FormAnalysis,
    FormAnalysisResult,
    FormAttestation,
    FormAttestationResult,
    FormCapability,
    FormCapabilityManifest,
    FormControl,
    FormEditReceipt,
    FormEditResult,
    FormFailure,
    FormFailureKind,
    FormOperationName,
    FormToolProvenance,
    FormToolScript,
    form_source_path,
    object_source_path,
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

_SUPPORTED_OBJECT_TYPES = ("Catalog", "Document")
_INFO_SKILL = "form-info"
_INFO_SCRIPT = "scripts/form-info.ps1"
_EDIT_SKILL = "form-edit"
_EDIT_SCRIPT = "scripts/form-edit.ps1"
_VALIDATE_SKILL = "form-validate"
_VALIDATE_SCRIPT = "scripts/form-validate.ps1"


class PinnedFormEditor:
    """Narrow managed-form editor backed by pinned cc-1c-skills form operations."""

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
            raise ValueError("form source_root must be an existing directory")
        self._runner = runner
        self._powershell_executable = powershell_executable
        catalog = SkillCatalog(materialized_skills)

        self._scripts: dict[str, Path] = {}
        self._script_identities: dict[str, tuple[int, int, int]] = {}
        provenance_scripts: list[FormToolScript] = []
        for skill_id, resource_path in (
            (_INFO_SKILL, _INFO_SCRIPT),
            (_EDIT_SKILL, _EDIT_SCRIPT),
            (_VALIDATE_SKILL, _VALIDATE_SCRIPT),
        ):
            loaded = catalog.load(
                skill_id,
                resources=(resource_path,),
                max_context_bytes=1024 * 1024,
            )
            resource = loaded.resources[0]
            skill_dir = PurePosixPath(loaded.descriptor.source_path).parent
            script = catalog.root.joinpath(*skill_dir.parts, *PurePosixPath(resource.path).parts)
            try:
                info = script.lstat()
            except OSError as exc:
                raise ValueError(f"pinned {skill_id} script cannot be inspected: {exc}") from exc
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ValueError(f"pinned {skill_id} script must be a real regular file")
            self._scripts[skill_id] = script
            self._script_identities[skill_id] = (info.st_dev, info.st_ino, info.st_size)
            provenance_scripts.append(
                FormToolScript(
                    skill_id,
                    (skill_dir / resource.path).as_posix(),
                    resource.sha256,
                )
            )
        self._provenance = FormToolProvenance(
            UPSTREAM_REPOSITORY,
            PINNED_REVISION,
            tuple(provenance_scripts),
        )
        integrity_error = self._integrity_error()
        if integrity_error is not None:
            raise ValueError(integrity_error)

    def capabilities(self) -> FormCapabilityManifest:
        integrity_error = self._integrity_error()
        available = integrity_error is None
        return FormCapabilityManifest(
            tuple(
                FormCapability(
                    operation,
                    available,
                    _SUPPORTED_OBJECT_TYPES if available else (),
                    provenance=self._provenance if available else None,
                    unavailable_reason=integrity_error,
                )
                for operation in (
                    FormOperationName.ANALYZE_FORM,
                    FormOperationName.ADD_BOUND_INPUT_FIELD,
                    FormOperationName.ATTEST_BOUND_INPUT_FIELD,
                )
            )
        )

    async def analyze_form(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormAnalysisResult:
        started_at = perf_counter()
        invalid = self._request_error(request, require_supported_layout=False)
        if invalid is not None:
            kind, message = invalid
            return _analysis_failure(request, started_at, kind, message)
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _analysis_failure(
                request,
                started_at,
                FormFailureKind.CANCELLED,
                "form analysis cancelled before source inspection",
                status=OperationStatus.CANCELLED,
            )
        prepared = self._read_sources(request)
        if isinstance(prepared, FormFailure):
            return _analysis_failure(
                request,
                started_at,
                prepared.kind,
                prepared.message,
                retryability=prepared.retryability,
            )
        form_bytes, object_bytes = prepared
        binding_error = _binding_error(object_bytes, request)
        if binding_error is not None:
            kind, message = binding_error
            return _analysis_failure(request, started_at, kind, message)
        semantic = _analyze_form_bytes(form_bytes)
        if isinstance(semantic, FormFailure):
            return _analysis_failure(
                request,
                started_at,
                semantic.kind,
                semantic.message,
                retryability=semantic.retryability,
            )
        integrity_error = self._integrity_error()
        if integrity_error is not None:
            return _analysis_failure(
                request,
                started_at,
                FormFailureKind.SOURCE_VALIDATION,
                integrity_error,
            )
        form_path = self._source_path(form_source_path(request.target, request.form_name))
        outcome = await self._run_script(
            _INFO_SKILL,
            ("-FormPath", str(form_path)),
            controls,
        )
        if isinstance(outcome, ProcessStartupError):
            return _analysis_failure(
                request,
                started_at,
                FormFailureKind.EDITOR_STARTUP,
                f"pinned form-info could not start: {outcome}",
                retryability=Retryability.SAFE,
            )
        diagnostics = _process_diagnostics("form-info", outcome.stdout, outcome.stderr)
        process_error = _readonly_process_error(outcome, "form-info")
        if process_error is not None:
            kind, message, status, retryability = process_error
            return _analysis_failure(
                request,
                started_at,
                kind,
                message,
                status=status,
                retryability=retryability,
                diagnostics=diagnostics,
            )
        return FormAnalysisResult(
            FormOperationName.ANALYZE_FORM,
            OperationStatus.SUCCEEDED,
            max(0.0, perf_counter() - started_at),
            request,
            analysis=FormAnalysis(
                request.target,
                request.form_name,
                form_source_path(request.target, request.form_name),
                hashlib.sha256(form_bytes).hexdigest(),
                semantic,
            ),
            diagnostics=diagnostics,
        )

    async def add_bound_input_field(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormEditResult:
        started_at = perf_counter()
        invalid = self._request_error(request, require_supported_layout=True)
        if invalid is not None:
            kind, message = invalid
            return _edit_failure(request, started_at, kind, message)
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _edit_failure(
                request,
                started_at,
                FormFailureKind.CANCELLED,
                "form edit cancelled before source inspection",
                status=OperationStatus.CANCELLED,
            )
        prepared = self._read_sources(request)
        if isinstance(prepared, FormFailure):
            return _edit_failure(
                request,
                started_at,
                prepared.kind,
                prepared.message,
                retryability=prepared.retryability,
            )
        before, object_bytes = prepared
        binding_error = _binding_error(object_bytes, request)
        if binding_error is not None:
            kind, message = binding_error
            return _edit_failure(request, started_at, kind, message)
        before_controls = _analyze_form_bytes(before)
        if isinstance(before_controls, FormFailure):
            return _edit_failure(
                request,
                started_at,
                before_controls.kind,
                before_controls.message,
                retryability=before_controls.retryability,
            )
        wanted = request.control_name.casefold()
        if any(item.name.casefold() == wanted for item in before_controls):
            return _edit_failure(
                request,
                started_at,
                FormFailureKind.DUPLICATE_CONTROL,
                f"managed-form control already exists: {request.control_name}",
            )
        integrity_error = self._integrity_error()
        if integrity_error is not None:
            return _edit_failure(
                request,
                started_at,
                FormFailureKind.SOURCE_VALIDATION,
                integrity_error,
            )

        form_path = self._source_path(form_source_path(request.target, request.form_name))
        info_outcome = await self._run_script(
            _INFO_SKILL,
            ("-FormPath", str(form_path)),
            controls,
        )
        if isinstance(info_outcome, ProcessStartupError):
            return _edit_failure(
                request,
                started_at,
                FormFailureKind.EDITOR_STARTUP,
                f"pinned form-info could not start: {info_outcome}",
                retryability=Retryability.SAFE,
            )
        diagnostics = list(_process_diagnostics("form-info", info_outcome.stdout, info_outcome.stderr))
        info_error = _readonly_process_error(info_outcome, "form-info")
        if info_error is not None:
            kind, message, status, retryability = info_error
            return _edit_failure(
                request,
                started_at,
                kind,
                message,
                status=status,
                retryability=retryability,
                diagnostics=tuple(diagnostics),
            )

        with tempfile.TemporaryDirectory(prefix="onec-ai-form-edit-") as temporary:
            change_path = Path(temporary) / "change.json"
            change_path.write_text(
                json.dumps(
                    {
                        "elements": [
                            {
                                "input": request.control_name,
                                "path": request.data_path,
                            }
                        ]
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )
            edit_outcome = await self._run_script(
                _EDIT_SKILL,
                ("-FormPath", str(form_path), "-JsonPath", str(change_path)),
                controls,
            )
        if isinstance(edit_outcome, ProcessStartupError):
            return _edit_failure(
                request,
                started_at,
                FormFailureKind.EDITOR_STARTUP,
                f"pinned form-edit could not start: {edit_outcome}",
                retryability=Retryability.SAFE,
                diagnostics=tuple(diagnostics),
            )
        diagnostics.extend(_process_diagnostics("form-edit", edit_outcome.stdout, edit_outcome.stderr))

        if not edit_outcome.termination_confirmed:
            return _edit_failure(
                request,
                started_at,
                FormFailureKind.UNKNOWN_STATE,
                "form-edit termination is unconfirmed; source mutation state is unknown",
                status=OperationStatus.UNKNOWN,
                retryability=Retryability.AFTER_RECONCILIATION,
                mutation_state=MutationState.UNKNOWN,
                diagnostics=tuple(diagnostics),
            )
        try:
            after = form_path.read_bytes()
        except OSError as exc:
            return _edit_failure(
                request,
                started_at,
                FormFailureKind.UNKNOWN_STATE,
                f"cannot attest managed-form source after form-edit: {exc}",
                status=OperationStatus.UNKNOWN,
                retryability=Retryability.AFTER_RECONCILIATION,
                mutation_state=MutationState.UNKNOWN,
                diagnostics=tuple(diagnostics),
            )
        before_sha = hashlib.sha256(before).hexdigest()
        after_sha = hashlib.sha256(after).hexdigest()
        mutation_state = (
            MutationState.MUTATED if before_sha != after_sha else MutationState.NOT_MUTATED
        )
        edit_error = _mutating_process_error(edit_outcome, "form-edit", mutation_state)
        if edit_error is not None:
            kind, message, status, retryability = edit_error
            return _edit_failure(
                request,
                started_at,
                kind,
                message,
                status=status,
                retryability=retryability,
                mutation_state=mutation_state,
                diagnostics=tuple(diagnostics),
            )
        if mutation_state is not MutationState.MUTATED:
            return _edit_failure(
                request,
                started_at,
                FormFailureKind.EDITOR_FAILED,
                "form-edit reported success without a material Form.xml change",
                diagnostics=tuple(diagnostics),
            )
        semantic_error = _post_edit_error(before, after, request)
        if semantic_error is not None:
            return _edit_failure(
                request,
                started_at,
                FormFailureKind.SOURCE_VALIDATION,
                semantic_error,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )

        validate_outcome = await self._run_script(
            _VALIDATE_SKILL,
            ("-FormPath", str(form_path)),
            controls,
        )
        if isinstance(validate_outcome, ProcessStartupError):
            return _edit_failure(
                request,
                started_at,
                FormFailureKind.EDITOR_STARTUP,
                f"pinned form-validate could not start after mutation: {validate_outcome}",
                retryability=Retryability.AFTER_RECONCILIATION,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )
        diagnostics.extend(
            _process_diagnostics("form-validate", validate_outcome.stdout, validate_outcome.stderr)
        )
        validate_error = _mutating_validation_error(validate_outcome)
        if validate_error is not None:
            kind, message, status, retryability = validate_error
            return _edit_failure(
                request,
                started_at,
                kind,
                message,
                status=status,
                retryability=retryability,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )

        final_info = await self._run_script(
            _INFO_SKILL,
            ("-FormPath", str(form_path)),
            controls,
        )
        if isinstance(final_info, ProcessStartupError):
            return _edit_failure(
                request,
                started_at,
                FormFailureKind.EDITOR_STARTUP,
                f"pinned form-info could not start after validation: {final_info}",
                retryability=Retryability.AFTER_RECONCILIATION,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )
        diagnostics.extend(_process_diagnostics("form-info", final_info.stdout, final_info.stderr))
        final_info_error = _readonly_process_error(final_info, "form-info")
        if final_info_error is not None:
            kind, message, _status, _retryability = final_info_error
            return _edit_failure(
                request,
                started_at,
                kind,
                message,
                retryability=Retryability.AFTER_RECONCILIATION,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )
        final_error = _verify_requested_control(after, request)
        if final_error is not None:
            return _edit_failure(
                request,
                started_at,
                FormFailureKind.SOURCE_VALIDATION,
                final_error,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )
        return FormEditResult(
            FormOperationName.ADD_BOUND_INPUT_FIELD,
            OperationStatus.SUCCEEDED,
            max(0.0, perf_counter() - started_at),
            request,
            receipt=FormEditReceipt(
                request.target,
                request.form_name,
                request.control_name,
                request.data_path,
                form_source_path(request.target, request.form_name),
                before_sha,
                after_sha,
                self._provenance,
            ),
            diagnostics=tuple(diagnostics),
        )

    async def attest_bound_input_field(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormAttestationResult:
        started_at = perf_counter()
        invalid = self._request_error(request, require_supported_layout=True)
        if invalid is not None:
            kind, message = invalid
            return _attestation_failure(request, started_at, kind, message)
        prepared = self._read_sources(request)
        if isinstance(prepared, FormFailure):
            return _attestation_failure(
                request,
                started_at,
                prepared.kind,
                prepared.message,
                retryability=prepared.retryability,
            )
        form_bytes, object_bytes = prepared
        binding_error = _binding_error(object_bytes, request)
        if binding_error is not None:
            kind, message = binding_error
            return _attestation_failure(request, started_at, kind, message)
        semantic_error = _verify_requested_control(form_bytes, request)
        if semantic_error is not None:
            return _attestation_failure(
                request,
                started_at,
                FormFailureKind.SOURCE_VALIDATION,
                semantic_error,
            )
        integrity_error = self._integrity_error()
        if integrity_error is not None:
            return _attestation_failure(
                request,
                started_at,
                FormFailureKind.SOURCE_VALIDATION,
                integrity_error,
            )
        form_path = self._source_path(form_source_path(request.target, request.form_name))
        diagnostics: list[Diagnostic] = []
        for skill_id in (_VALIDATE_SKILL, _INFO_SKILL):
            outcome = await self._run_script(
                skill_id,
                ("-FormPath", str(form_path)),
                controls,
            )
            if isinstance(outcome, ProcessStartupError):
                return _attestation_failure(
                    request,
                    started_at,
                    FormFailureKind.EDITOR_STARTUP,
                    f"pinned {skill_id} could not start: {outcome}",
                    retryability=Retryability.SAFE,
                    diagnostics=tuple(diagnostics),
                )
            diagnostics.extend(_process_diagnostics(skill_id, outcome.stdout, outcome.stderr))
            process_error = _readonly_process_error(outcome, skill_id)
            if process_error is not None:
                kind, message, status, retryability = process_error
                if skill_id == _VALIDATE_SKILL:
                    kind = FormFailureKind.VALIDATION_FAILED
                return _attestation_failure(
                    request,
                    started_at,
                    kind,
                    message,
                    status=status,
                    retryability=retryability,
                    diagnostics=tuple(diagnostics),
                )
        try:
            final_bytes = form_path.read_bytes()
        except OSError as exc:
            return _attestation_failure(
                request,
                started_at,
                FormFailureKind.SOURCE_VALIDATION,
                f"cannot reread managed-form source after attestation: {exc}",
                diagnostics=tuple(diagnostics),
            )
        if final_bytes != form_bytes:
            return _attestation_failure(
                request,
                started_at,
                FormFailureKind.SOURCE_VALIDATION,
                "read-only form attestation changed Form.xml bytes",
                diagnostics=tuple(diagnostics),
            )
        return FormAttestationResult(
            FormOperationName.ATTEST_BOUND_INPUT_FIELD,
            OperationStatus.SUCCEEDED,
            max(0.0, perf_counter() - started_at),
            request,
            attestation=FormAttestation(
                request.target,
                request.form_name,
                request.control_name,
                request.data_path,
                form_source_path(request.target, request.form_name),
                hashlib.sha256(final_bytes).hexdigest(),
                self._provenance.attestation_id,
            ),
            diagnostics=tuple(diagnostics),
        )

    def _request_error(
        self,
        request: AddBoundInputFieldRequest,
        *,
        require_supported_layout: bool,
    ) -> tuple[FormFailureKind, str] | None:
        if request.target.object_type not in _SUPPORTED_OBJECT_TYPES:
            return (
                FormFailureKind.INVALID_REQUEST,
                f"unsupported managed-form object type: {request.target.object_type}",
            )
        if require_supported_layout and (request.parent is not None or request.after is not None):
            return (
                FormFailureKind.UNSUPPORTED_LAYOUT,
                "Product Alpha supports only root-level append placement for bound input fields",
            )
        return None

    def _read_sources(
        self,
        request: AddBoundInputFieldRequest,
    ) -> tuple[bytes, bytes] | FormFailure:
        form_relative = form_source_path(request.target, request.form_name)
        object_relative = object_source_path(request.target)
        form_path = self._source_path(form_relative)
        object_path = self._source_path(object_relative)
        if not form_path.is_file():
            return FormFailure(
                FormFailureKind.TARGET_NOT_FOUND,
                f"managed-form source not found: {form_relative.value}",
                Retryability.NEVER,
            )
        if not object_path.is_file():
            return FormFailure(
                FormFailureKind.TARGET_NOT_FOUND,
                f"metadata object source not found: {object_relative.value}",
                Retryability.NEVER,
            )
        try:
            form_bytes = form_path.read_bytes()
            object_bytes = object_path.read_bytes()
        except OSError as exc:
            return FormFailure(
                FormFailureKind.SOURCE_VALIDATION,
                f"managed-form source cannot be read: {exc}",
                Retryability.NEVER,
            )
        identity_error = _object_identity_error(object_bytes, request)
        if identity_error is not None:
            return FormFailure(
                FormFailureKind.SOURCE_VALIDATION,
                identity_error,
                Retryability.NEVER,
            )
        form_error = _form_identity_error(form_bytes)
        if form_error is not None:
            return FormFailure(
                FormFailureKind.SOURCE_VALIDATION,
                form_error,
                Retryability.NEVER,
            )
        return form_bytes, object_bytes

    def _source_path(self, relative: WorkspacePath) -> Path:
        target = self._source_root.joinpath(*relative.parts)
        resolved = target.resolve(strict=False)
        root = self._source_root.resolve(strict=True)
        if resolved != root and root not in resolved.parents:
            raise ValueError("managed-form source path escapes configured source root")
        current = root
        for part in relative.parts:
            current = current / part
            if current.exists() and current.is_symlink():
                raise ValueError("managed-form source path traverses a symlink")
        return target

    def _integrity_error(self) -> str | None:
        by_skill = {item.skill_id: item for item in self._provenance.scripts}
        for skill_id, script in self._scripts.items():
            try:
                info = script.lstat()
                data = script.read_bytes()
            except OSError as exc:
                return f"pinned {skill_id} script cannot be re-attested: {exc}"
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                return f"pinned {skill_id} script is no longer a real regular file"
            if (info.st_dev, info.st_ino, info.st_size) != self._script_identities[skill_id]:
                return f"pinned {skill_id} script file identity changed after materialization"
            if hashlib.sha256(data).hexdigest() != by_skill[skill_id].script_sha256:
                return f"pinned {skill_id} script bytes no longer match attested SHA-256"
        return None

    async def _run_script(
        self,
        skill_id: str,
        arguments: tuple[str, ...],
        controls: OperationControls,
    ):
        script = self._scripts[skill_id]
        request = ProcessRequest(
            executable=self._powershell_executable,
            arguments=(
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
                *arguments,
            ),
            cwd=script.parent,
        )
        try:
            return await self._runner.run(request, controls)
        except ProcessStartupError as exc:
            return exc


def _binding_error(
    object_bytes: bytes,
    request: AddBoundInputFieldRequest,
) -> tuple[FormFailureKind, str] | None:
    try:
        root = ET.fromstring(object_bytes)
    except ET.ParseError as exc:
        return FormFailureKind.SOURCE_VALIDATION, f"metadata object is not valid XML: {exc}"
    wanted = request.attribute_name.casefold()
    matches: list[str] = []
    for element in root.iter():
        if _local_name(element.tag) != "Attribute":
            continue
        name = _descendant_text(element, "Name")
        if name is not None and name.casefold() == wanted:
            matches.append(name)
    if not matches:
        return (
            FormFailureKind.METADATA_BINDING_MISSING,
            f"metadata attribute does not exist on target object: {request.attribute_name}",
        )
    if len(matches) != 1:
        return (
            FormFailureKind.METADATA_BINDING_AMBIGUOUS,
            f"metadata attribute binding is ambiguous: {request.attribute_name}",
        )
    return None


def _object_identity_error(
    object_bytes: bytes,
    request: AddBoundInputFieldRequest,
) -> str | None:
    try:
        root = ET.fromstring(object_bytes)
    except ET.ParseError as exc:
        return f"metadata object is not valid XML: {exc}"
    candidates = [item for item in root.iter() if _local_name(item.tag) == request.target.object_type]
    if len(candidates) != 1:
        return f"metadata source must contain exactly one {request.target.object_type}"
    name = _descendant_text(candidates[0], "Name")
    if name != request.target.name:
        return f"metadata source object name {name!r} does not match {request.target.name!r}"
    return None


def _form_identity_error(form_bytes: bytes) -> str | None:
    try:
        root = ET.fromstring(form_bytes)
    except ET.ParseError as exc:
        return f"managed-form source is not valid XML: {exc}"
    if _local_name(root.tag) != "Form":
        return "managed-form source root must be Form"
    return None


def _analyze_form_bytes(form_bytes: bytes) -> tuple[FormControl, ...] | FormFailure:
    form_error = _form_identity_error(form_bytes)
    if form_error is not None:
        return FormFailure(FormFailureKind.SOURCE_VALIDATION, form_error, Retryability.NEVER)
    root = ET.fromstring(form_bytes)
    controls: list[FormControl] = []
    seen: set[str] = set()
    for element in root.iter():
        name = _element_name(element)
        if name is None:
            continue
        kind = _local_name(element.tag)
        if kind in {"Form", "ChildItems", "ContextMenu", "ExtendedTooltip", "AutoCommandBar"}:
            continue
        key = name.casefold()
        if key in seen:
            return FormFailure(
                FormFailureKind.SOURCE_VALIDATION,
                f"managed-form source contains duplicate named element: {name}",
                Retryability.NEVER,
            )
        seen.add(key)
        data_path = _direct_child_text(element, "DataPath")
        controls.append(FormControl(name, kind, data_path))
    return tuple(controls)


def _verify_requested_control(
    form_bytes: bytes,
    request: AddBoundInputFieldRequest,
) -> str | None:
    try:
        root = ET.fromstring(form_bytes)
    except ET.ParseError as exc:
        return f"managed-form source is not valid XML: {exc}"
    matches = [
        item
        for item in root.iter()
        if _local_name(item.tag) == "InputField"
        and (_element_name(item) or "").casefold() == request.control_name.casefold()
    ]
    if len(matches) != 1:
        return (
            f"managed-form edit must produce exactly one InputField named {request.control_name}; "
            f"found {len(matches)}"
        )
    data_path = _direct_child_text(matches[0], "DataPath")
    if data_path != request.data_path:
        return (
            f"managed-form InputField {request.control_name} binds to {data_path!r}, "
            f"expected {request.data_path!r}"
        )
    return None


def _post_edit_error(
    before: bytes,
    after: bytes,
    request: AddBoundInputFieldRequest,
) -> str | None:
    requested_error = _verify_requested_control(after, request)
    if requested_error is not None:
        return requested_error
    try:
        before_root = ET.fromstring(before)
        after_root = ET.fromstring(after)
    except ET.ParseError as exc:
        return f"cannot compare managed-form structure: {exc}"
    before_named = _named_element_bytes(before_root)
    after_named = _named_element_bytes(after_root)
    missing = sorted(set(before_named) - set(after_named))
    if missing:
        return "form-edit removed existing named elements: " + ", ".join(missing)
    changed_existing = sorted(
        name for name, value in before_named.items() if after_named.get(name) != value
    )
    if changed_existing:
        return "form-edit rewrote existing named elements: " + ", ".join(changed_existing)
    added = sorted(set(after_named) - set(before_named))
    wanted = request.control_name.casefold()
    unrelated = [name for name in added if not name.casefold().startswith(wanted)]
    if unrelated:
        return "form-edit added unrelated named elements: " + ", ".join(unrelated)
    if not any(name.casefold() == wanted for name in added):
        return "form-edit did not add the requested named InputField"
    return None


def _named_element_bytes(root: ET.Element) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    for element in root.iter():
        name = _element_name(element)
        if name is None:
            continue
        kind = _local_name(element.tag)
        if kind in {"Form", "ChildItems"}:
            continue
        result[name] = ET.tostring(element, encoding="utf-8")
    return result


def _element_name(element: ET.Element) -> str | None:
    value = element.attrib.get("name") or element.attrib.get("Name")
    if value is not None and value.strip():
        return value.strip()
    return _direct_child_text(element, "Name")


def _direct_child_text(element: ET.Element, local_name: str) -> str | None:
    for child in element:
        if _local_name(child.tag) == local_name and child.text is not None:
            value = child.text.strip()
            if value:
                return value
    return None


def _descendant_text(element: ET.Element, local_name: str) -> str | None:
    for child in element.iter():
        if _local_name(child.tag) == local_name and child.text is not None:
            value = child.text.strip()
            if value:
                return value
    return None


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _readonly_process_error(outcome, label: str):
    if not outcome.termination_confirmed:
        return (
            FormFailureKind.ANALYSIS_FAILED,
            f"{label} termination is unconfirmed",
            OperationStatus.FAILED,
            Retryability.SAFE,
        )
    if outcome.cancelled:
        return (
            FormFailureKind.CANCELLED,
            f"{label} was cancelled",
            OperationStatus.CANCELLED,
            Retryability.NEVER,
        )
    if outcome.timed_out:
        return (
            FormFailureKind.TIMEOUT,
            f"{label} exceeded its operation time bound",
            OperationStatus.FAILED,
            Retryability.SAFE,
        )
    if not outcome.started or outcome.exit_code != 0:
        return (
            FormFailureKind.ANALYSIS_FAILED,
            f"{label} failed with exit code {outcome.exit_code}",
            OperationStatus.FAILED,
            Retryability.NEVER,
        )
    return None


def _mutating_process_error(outcome, label: str, mutation_state: MutationState):
    if outcome.cancelled:
        return (
            FormFailureKind.CANCELLED,
            f"{label} was cancelled",
            OperationStatus.CANCELLED,
            Retryability.NEVER,
        )
    if outcome.timed_out:
        return (
            FormFailureKind.TIMEOUT,
            f"{label} exceeded its operation time bound",
            OperationStatus.FAILED,
            (
                Retryability.AFTER_RECONCILIATION
                if mutation_state is MutationState.MUTATED
                else Retryability.SAFE
            ),
        )
    if not outcome.started or outcome.exit_code != 0:
        return (
            FormFailureKind.EDITOR_FAILED,
            f"{label} failed with exit code {outcome.exit_code}",
            OperationStatus.FAILED,
            Retryability.NEVER,
        )
    return None


def _mutating_validation_error(outcome):
    if not outcome.termination_confirmed:
        return (
            FormFailureKind.VALIDATION_FAILED,
            "form-validate termination is unconfirmed after a managed-form mutation",
            OperationStatus.FAILED,
            Retryability.AFTER_RECONCILIATION,
        )
    if outcome.cancelled:
        return (
            FormFailureKind.CANCELLED,
            "form-validate was cancelled after a managed-form mutation",
            OperationStatus.CANCELLED,
            Retryability.NEVER,
        )
    if outcome.timed_out:
        return (
            FormFailureKind.TIMEOUT,
            "form-validate exceeded its operation time bound after a managed-form mutation",
            OperationStatus.FAILED,
            Retryability.AFTER_RECONCILIATION,
        )
    if not outcome.started or outcome.exit_code != 0:
        return (
            FormFailureKind.VALIDATION_FAILED,
            f"form-validate failed with exit code {outcome.exit_code}",
            OperationStatus.FAILED,
            Retryability.NEVER,
        )
    return None


def _process_diagnostics(label: str, stdout: str, stderr: str) -> tuple[Diagnostic, ...]:
    diagnostics: list[Diagnostic] = []
    if stdout.strip():
        diagnostics.append(Diagnostic.bounded(f"{label}-stdout", stdout.strip(), stdout))
    if stderr.strip():
        diagnostics.append(Diagnostic.bounded(f"{label}-stderr", stderr.strip(), stderr))
    return tuple(diagnostics)


def _analysis_failure(
    request: AddBoundInputFieldRequest,
    started_at: float,
    kind: FormFailureKind,
    message: str,
    *,
    status: OperationStatus = OperationStatus.FAILED,
    retryability: Retryability = Retryability.NEVER,
    diagnostics: tuple[Diagnostic, ...] = (),
) -> FormAnalysisResult:
    return FormAnalysisResult(
        FormOperationName.ANALYZE_FORM,
        status,
        max(0.0, perf_counter() - started_at),
        request,
        diagnostics=diagnostics,
        failure=FormFailure(kind, message, retryability),
    )


def _edit_failure(
    request: AddBoundInputFieldRequest,
    started_at: float,
    kind: FormFailureKind,
    message: str,
    *,
    status: OperationStatus = OperationStatus.FAILED,
    retryability: Retryability = Retryability.NEVER,
    mutation_state: MutationState = MutationState.NOT_MUTATED,
    diagnostics: tuple[Diagnostic, ...] = (),
) -> FormEditResult:
    return FormEditResult(
        FormOperationName.ADD_BOUND_INPUT_FIELD,
        status,
        max(0.0, perf_counter() - started_at),
        request,
        diagnostics=diagnostics,
        failure=FormFailure(kind, message, retryability, mutation_state),
    )


def _attestation_failure(
    request: AddBoundInputFieldRequest,
    started_at: float,
    kind: FormFailureKind,
    message: str,
    *,
    status: OperationStatus = OperationStatus.FAILED,
    retryability: Retryability = Retryability.NEVER,
    diagnostics: tuple[Diagnostic, ...] = (),
) -> FormAttestationResult:
    return FormAttestationResult(
        FormOperationName.ATTEST_BOUND_INPUT_FIELD,
        status,
        max(0.0, perf_counter() - started_at),
        request,
        diagnostics=diagnostics,
        failure=FormFailure(kind, message, retryability),
    )


__all__ = ["PinnedFormEditor"]
