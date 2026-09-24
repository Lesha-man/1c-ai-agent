from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import xml.etree.ElementTree as ET
from copy import deepcopy
from pathlib import Path, PurePosixPath
from time import perf_counter

from integrations.onec_cli.process import (
    ProcessOutcome,
    ProcessRequest,
    ProcessRunner,
    ProcessStartupError,
)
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
_INFO = "form-info"
_EDIT = "form-edit"
_VALIDATE = "form-validate"
_RESOURCES = {
    _INFO: "scripts/form-info.ps1",
    _EDIT: "scripts/form-edit.ps1",
    _VALIDATE: "scripts/form-validate.ps1",
}
_STANDARD_BINDINGS = {
    "Catalog": frozenset({"Code", "Description"}),
    "Document": frozenset({"Number", "Date"}),
}
_UI_CONTROL_KINDS = frozenset(
    {
        "InputField",
        "CheckBoxField",
        "LabelDecoration",
        "LabelField",
        "PictureDecoration",
        "PictureField",
        "Table",
        "UsualGroup",
        "Button",
        "ButtonGroup",
        "Pages",
        "Page",
    }
)
_ProcessFailure = tuple[FormFailureKind, str, OperationStatus, Retryability]


class PinnedFormEditor:
    """Narrow managed-form editor backed by pinned cc-1c-skills form operations."""

    def __init__(
        self,
        source_root: Path,
        materialized_skills: Path,
        runner: ProcessRunner,
        *,
        powershell_executable: Path = Path("powershell.exe"),
        logical_base_root: Path | None = None,
    ) -> None:
        self._root = Path(os.path.abspath(os.fspath(source_root)))
        if not self._root.is_dir():
            raise ValueError("form source_root must be an existing directory")
        self._logical_base_root = (
            None
            if logical_base_root is None
            else Path(os.path.abspath(os.fspath(logical_base_root)))
        )
        if self._logical_base_root is not None and not self._logical_base_root.is_dir():
            raise ValueError("form logical_base_root must be an existing directory")
        self._runner = runner
        self._powershell = powershell_executable
        catalog = SkillCatalog(materialized_skills)
        self._scripts: dict[str, Path] = {}
        self._identities: dict[str, tuple[int, int, int]] = {}
        provenance: list[FormToolScript] = []
        for skill_id, resource_path in _RESOURCES.items():
            loaded = catalog.load(
                skill_id,
                resources=(resource_path,),
                max_context_bytes=1_048_576,
            )
            resource = loaded.resources[0]
            skill_dir = PurePosixPath(loaded.descriptor.source_path).parent
            script = catalog.root.joinpath(
                *skill_dir.parts,
                *PurePosixPath(resource.path).parts,
            )
            info = script.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ValueError(f"pinned {skill_id} script must be a real regular file")
            self._scripts[skill_id] = script
            self._identities[skill_id] = (info.st_dev, info.st_ino, info.st_size)
            provenance.append(
                FormToolScript(
                    skill_id,
                    (skill_dir / resource.path).as_posix(),
                    resource.sha256,
                )
            )
        self._provenance = FormToolProvenance(
            UPSTREAM_REPOSITORY,
            PINNED_REVISION,
            tuple(provenance),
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
                for operation in FormOperationName
            )
        )

    async def analyze_form(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormAnalysisResult:
        started = perf_counter()
        preflight = self._request_error(request, require_root=False)
        if preflight is not None:
            return _analysis_failure(request, started, *preflight)
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _analysis_failure(
                request,
                started,
                FormFailureKind.CANCELLED,
                "form analysis cancelled before source inspection",
                status=OperationStatus.CANCELLED,
            )
        loaded = self._read_sources(request)
        if isinstance(loaded, FormFailure):
            return _analysis_failure(
                request,
                started,
                loaded.kind,
                loaded.message,
                retryability=loaded.retryability,
            )
        form_bytes, object_bytes = loaded
        binding_error = _binding_error(object_bytes, request)
        if binding_error is not None:
            return _analysis_failure(request, started, *binding_error)
        parsed = _controls(form_bytes)
        if isinstance(parsed, FormFailure):
            return _analysis_failure(
                request,
                started,
                parsed.kind,
                parsed.message,
                retryability=parsed.retryability,
            )
        outcome = await self._invoke(_INFO, request, controls)
        if isinstance(outcome, ProcessStartupError):
            return _analysis_failure(
                request,
                started,
                FormFailureKind.EDITOR_STARTUP,
                f"pinned form-info could not start: {outcome}",
                retryability=Retryability.SAFE,
            )
        diagnostics = _diagnostics(_INFO, outcome)
        process_error = _readonly_error(outcome, _INFO)
        if process_error is not None:
            return _analysis_failure(
                request,
                started,
                process_error[0],
                process_error[1],
                status=process_error[2],
                retryability=process_error[3],
                diagnostics=diagnostics,
            )
        return FormAnalysisResult(
            FormOperationName.ANALYZE_FORM,
            OperationStatus.SUCCEEDED,
            _duration(started),
            request,
            analysis=FormAnalysis(
                request.target,
                request.form_name,
                form_source_path(request.target, request.form_name),
                hashlib.sha256(form_bytes).hexdigest(),
                parsed,
            ),
            diagnostics=diagnostics,
        )

    async def add_bound_input_field(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormEditResult:
        started = perf_counter()
        preflight = self._request_error(request, require_root=True)
        if preflight is not None:
            return _edit_failure(request, started, *preflight)
        loaded = self._read_sources(request)
        if isinstance(loaded, FormFailure):
            return _edit_failure(
                request,
                started,
                loaded.kind,
                loaded.message,
                retryability=loaded.retryability,
            )
        before, object_bytes = loaded
        binding_error = _binding_error(object_bytes, request)
        if binding_error is not None:
            return _edit_failure(request, started, *binding_error)
        parsed = _controls(before)
        if isinstance(parsed, FormFailure):
            return _edit_failure(
                request,
                started,
                parsed.kind,
                parsed.message,
                retryability=parsed.retryability,
            )
        wanted = request.control_name.casefold()
        if any(item.name.casefold() == wanted for item in parsed):
            return _edit_failure(
                request,
                started,
                FormFailureKind.DUPLICATE_CONTROL,
                f"managed-form control already exists: {request.control_name}",
            )
        if request.group_name is not None and any(
            item.name.casefold() == request.group_name.casefold() for item in parsed
        ):
            return _edit_failure(
                request,
                started,
                FormFailureKind.DUPLICATE_CONTROL,
                f"managed-form group already exists: {request.group_name}",
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _edit_failure(
                request,
                started,
                FormFailureKind.CANCELLED,
                "form edit cancelled before upstream mutation",
                status=OperationStatus.CANCELLED,
            )

        diagnostics: list[Diagnostic] = []
        pre_info = await self._invoke(_INFO, request, controls)
        if isinstance(pre_info, ProcessStartupError):
            return _edit_failure(
                request,
                started,
                FormFailureKind.EDITOR_STARTUP,
                f"pinned form-info could not start: {pre_info}",
                retryability=Retryability.SAFE,
            )
        diagnostics.extend(_diagnostics(_INFO, pre_info))
        process_error = _readonly_error(pre_info, _INFO)
        if process_error is not None:
            return _edit_failure(
                request,
                started,
                process_error[0],
                process_error[1],
                status=process_error[2],
                retryability=process_error[3],
                diagnostics=tuple(diagnostics),
            )

        form_path = self._path(form_source_path(request.target, request.form_name))
        with tempfile.TemporaryDirectory(prefix="onec-ai-form-edit-") as temporary:
            change_path = Path(temporary) / "change.json"
            field = {
                "input": request.control_name,
                "path": request.data_path,
            }
            element = (
                field
                if request.group_name is None
                else {
                    "group": request.group_name,
                    "children": [field],
                }
            )
            change_path.write_text(
                json.dumps(
                    {"elements": [element]},
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )
            edit = await self._run(
                _EDIT,
                ("-FormPath", str(form_path), "-JsonPath", str(change_path)),
                controls,
            )
        if isinstance(edit, ProcessStartupError):
            return _edit_failure(
                request,
                started,
                FormFailureKind.EDITOR_STARTUP,
                f"pinned form-edit could not start: {edit}",
                retryability=Retryability.SAFE,
                diagnostics=tuple(diagnostics),
            )
        diagnostics.extend(_diagnostics(_EDIT, edit))
        if not edit.termination_confirmed:
            return _edit_failure(
                request,
                started,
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
                started,
                FormFailureKind.UNKNOWN_STATE,
                f"cannot attest managed-form source after form-edit: {exc}",
                status=OperationStatus.UNKNOWN,
                retryability=Retryability.AFTER_RECONCILIATION,
                mutation_state=MutationState.UNKNOWN,
                diagnostics=tuple(diagnostics),
            )
        before_sha = hashlib.sha256(before).hexdigest()
        after_sha = hashlib.sha256(after).hexdigest()
        mutation = MutationState.MUTATED if before_sha != after_sha else MutationState.NOT_MUTATED
        process_error = _mutating_error(edit, _EDIT, mutation)
        if process_error is not None:
            return _edit_failure(
                request,
                started,
                process_error[0],
                process_error[1],
                status=process_error[2],
                retryability=process_error[3],
                mutation_state=mutation,
                diagnostics=tuple(diagnostics),
            )
        if mutation is not MutationState.MUTATED:
            return _edit_failure(
                request,
                started,
                FormFailureKind.EDITOR_FAILED,
                "form-edit reported success without a material Form.xml change",
                diagnostics=tuple(diagnostics),
            )
        semantic_error = _post_edit_error(before, after, request)
        if semantic_error is not None:
            return _edit_failure(
                request,
                started,
                FormFailureKind.SOURCE_VALIDATION,
                semantic_error,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )

        validation = await self._invoke(_VALIDATE, request, controls)
        if isinstance(validation, ProcessStartupError):
            return _edit_failure(
                request,
                started,
                FormFailureKind.EDITOR_STARTUP,
                f"pinned form-validate could not start after mutation: {validation}",
                retryability=Retryability.AFTER_RECONCILIATION,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )
        diagnostics.extend(_diagnostics(_VALIDATE, validation))
        validation_error = _validation_error(validation)
        if validation_error is not None:
            return _edit_failure(
                request,
                started,
                validation_error[0],
                validation_error[1],
                status=validation_error[2],
                retryability=validation_error[3],
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )

        post_info = await self._invoke(_INFO, request, controls)
        if isinstance(post_info, ProcessStartupError):
            return _edit_failure(
                request,
                started,
                FormFailureKind.EDITOR_STARTUP,
                f"pinned form-info could not start after validation: {post_info}",
                retryability=Retryability.AFTER_RECONCILIATION,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )
        diagnostics.extend(_diagnostics(_INFO, post_info))
        process_error = _readonly_error(post_info, _INFO)
        if process_error is not None:
            return _edit_failure(
                request,
                started,
                process_error[0],
                process_error[1],
                retryability=Retryability.AFTER_RECONCILIATION,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )
        semantic_error = _verify_control(after, request)
        if semantic_error is not None:
            return _edit_failure(
                request,
                started,
                FormFailureKind.SOURCE_VALIDATION,
                semantic_error,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )
        return FormEditResult(
            request.edit_operation,
            OperationStatus.SUCCEEDED,
            _duration(started),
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
                request.group_name,
            ),
            diagnostics=tuple(diagnostics),
        )

    async def add_bound_input_group(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormEditResult:
        if request.group_name is None:
            started = perf_counter()
            return _edit_failure(
                request,
                started,
                FormFailureKind.INVALID_REQUEST,
                "group form edit requires group_name",
            )
        return await self.add_bound_input_field(request, controls)

    async def attest_bound_input_field(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormAttestationResult:
        started = perf_counter()
        preflight = self._request_error(request, require_root=True)
        if preflight is not None:
            return _attestation_failure(request, started, *preflight)
        loaded = self._read_sources(request)
        if isinstance(loaded, FormFailure):
            return _attestation_failure(
                request,
                started,
                loaded.kind,
                loaded.message,
                retryability=loaded.retryability,
            )
        form_bytes, object_bytes = loaded
        binding_error = _binding_error(object_bytes, request)
        if binding_error is not None:
            return _attestation_failure(request, started, *binding_error)
        semantic_error = _verify_control(form_bytes, request)
        if semantic_error is not None:
            return _attestation_failure(
                request,
                started,
                FormFailureKind.SOURCE_VALIDATION,
                semantic_error,
            )
        diagnostics: list[Diagnostic] = []
        for skill_id in (_VALIDATE, _INFO):
            outcome = await self._invoke(skill_id, request, controls)
            if isinstance(outcome, ProcessStartupError):
                return _attestation_failure(
                    request,
                    started,
                    FormFailureKind.EDITOR_STARTUP,
                    f"pinned {skill_id} could not start: {outcome}",
                    retryability=Retryability.SAFE,
                    diagnostics=tuple(diagnostics),
                )
            diagnostics.extend(_diagnostics(skill_id, outcome))
            process_error = _readonly_error(outcome, skill_id)
            if process_error is not None:
                kind = (
                    FormFailureKind.VALIDATION_FAILED if skill_id == _VALIDATE else process_error[0]
                )
                return _attestation_failure(
                    request,
                    started,
                    kind,
                    process_error[1],
                    status=process_error[2],
                    retryability=process_error[3],
                    diagnostics=tuple(diagnostics),
                )
        try:
            final_bytes = self._path(
                form_source_path(request.target, request.form_name)
            ).read_bytes()
        except (OSError, ValueError):
            return _attestation_failure(
                request,
                started,
                FormFailureKind.SOURCE_VALIDATION,
                "managed-form source could not be safely re-attested after read-only validation",
                diagnostics=tuple(diagnostics),
            )
        if final_bytes != form_bytes:
            return _attestation_failure(
                request,
                started,
                FormFailureKind.SOURCE_VALIDATION,
                "read-only form attestation changed Form.xml bytes",
                diagnostics=tuple(diagnostics),
            )
        return FormAttestationResult(
            FormOperationName.ATTEST_BOUND_INPUT_FIELD,
            OperationStatus.SUCCEEDED,
            _duration(started),
            request,
            attestation=FormAttestation(
                request.target,
                request.form_name,
                request.control_name,
                request.data_path,
                form_source_path(request.target, request.form_name),
                hashlib.sha256(final_bytes).hexdigest(),
                self._provenance.attestation_id,
                request.group_name,
            ),
            diagnostics=tuple(diagnostics),
        )

    def _request_error(
        self,
        request: AddBoundInputFieldRequest,
        *,
        require_root: bool,
    ) -> tuple[FormFailureKind, str] | None:
        if request.target.object_type not in _SUPPORTED_OBJECT_TYPES:
            return (
                FormFailureKind.INVALID_REQUEST,
                f"unsupported managed-form object type: {request.target.object_type}",
            )
        if require_root and (request.parent is not None or request.after is not None):
            return (
                FormFailureKind.UNSUPPORTED_LAYOUT,
                "Product Alpha supports only root-level append placement for bound input fields",
            )
        integrity_error = self._integrity_error()
        if integrity_error is not None:
            return FormFailureKind.SOURCE_VALIDATION, integrity_error
        return None

    def _read_sources(
        self,
        request: AddBoundInputFieldRequest,
    ) -> tuple[bytes, bytes] | FormFailure:
        form_relative = form_source_path(request.target, request.form_name)
        object_relative = object_source_path(request.target)
        try:
            form_path = self._path(form_relative)
            object_path = self._path(object_relative)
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
            form_bytes = form_path.read_bytes()
            source_object_bytes = object_path.read_bytes()
            authoritative_object_bytes = source_object_bytes
            if self._logical_base_root is not None:
                logical_object_path = self._path_under(
                    self._logical_base_root,
                    object_relative,
                )
                if not logical_object_path.is_file():
                    return FormFailure(
                        FormFailureKind.SOURCE_VALIDATION,
                        "logical-base metadata object source is unavailable: "
                        + object_relative.value,
                        Retryability.NEVER,
                    )
                authoritative_object_bytes = logical_object_path.read_bytes()
        except (OSError, ValueError) as exc:
            return FormFailure(
                FormFailureKind.SOURCE_VALIDATION,
                f"managed-form source cannot be read safely: {exc}",
                Retryability.NEVER,
            )
        identity_error = _object_identity_error(source_object_bytes, request)
        if identity_error is not None:
            return FormFailure(
                FormFailureKind.SOURCE_VALIDATION,
                identity_error,
                Retryability.NEVER,
            )
        authoritative_identity_error = _object_identity_error(
            authoritative_object_bytes,
            request,
        )
        if authoritative_identity_error is not None:
            return FormFailure(
                FormFailureKind.SOURCE_VALIDATION,
                "logical-base metadata identity is invalid: " + authoritative_identity_error,
                Retryability.NEVER,
            )
        default_form_error = _default_object_form_error(authoritative_object_bytes, request)
        if default_form_error is not None:
            return FormFailure(
                FormFailureKind.INVALID_REQUEST,
                default_form_error,
                Retryability.NEVER,
            )
        form_error = _form_identity_error(form_bytes)
        if form_error is not None:
            return FormFailure(
                FormFailureKind.SOURCE_VALIDATION,
                form_error,
                Retryability.NEVER,
            )
        return form_bytes, authoritative_object_bytes

    def _path(self, relative: WorkspacePath) -> Path:
        return self._path_under(self._root, relative)

    @staticmethod
    def _path_under(root: Path, relative: WorkspacePath) -> Path:
        resolved_root = root.resolve(strict=True)
        target = resolved_root.joinpath(*relative.parts)
        resolved = target.resolve(strict=False)
        if resolved != resolved_root and resolved_root not in resolved.parents:
            raise ValueError("managed-form source path escapes configured source root")
        current = resolved_root
        for part in relative.parts:
            current = current / part
            if current.exists() and current.is_symlink():
                raise ValueError("managed-form source path traverses a symlink")
        return target

    def _integrity_error(self) -> str | None:
        expected = {item.skill_id: item.script_sha256 for item in self._provenance.scripts}
        for skill_id, script in self._scripts.items():
            try:
                info = script.lstat()
                data = script.read_bytes()
            except OSError as exc:
                return f"pinned {skill_id} script cannot be re-attested: {exc}"
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                return f"pinned {skill_id} script is no longer a real regular file"
            if (info.st_dev, info.st_ino, info.st_size) != self._identities[skill_id]:
                return f"pinned {skill_id} script file identity changed after materialization"
            if hashlib.sha256(data).hexdigest() != expected[skill_id]:
                return f"pinned {skill_id} script bytes no longer match attested SHA-256"
        return None

    async def _invoke(
        self,
        skill_id: str,
        request: AddBoundInputFieldRequest,
        controls: OperationControls,
    ) -> ProcessOutcome | ProcessStartupError:
        form_path = self._path(form_source_path(request.target, request.form_name))
        return await self._run(
            skill_id,
            ("-FormPath", str(form_path)),
            controls,
        )

    async def _run(
        self,
        skill_id: str,
        arguments: tuple[str, ...],
        controls: OperationControls,
    ) -> ProcessOutcome | ProcessStartupError:
        script = self._scripts[skill_id]
        process = ProcessRequest(
            executable=self._powershell,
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
            return await self._runner.run(process, controls)
        except ProcessStartupError as exc:
            return exc


def _binding_error(
    object_bytes: bytes,
    request: AddBoundInputFieldRequest,
) -> tuple[FormFailureKind, str] | None:
    target = _target_object(object_bytes, request)
    if isinstance(target, str):
        return FormFailureKind.SOURCE_VALIDATION, target
    wanted = request.attribute_name.casefold()
    standard = _STANDARD_BINDINGS.get(request.target.object_type, frozenset())
    if any(item.casefold() == wanted for item in standard):
        return None
    child_objects = _first_child(target, "ChildObjects")
    matches: list[str] = []
    if child_objects is not None:
        for element in child_objects:
            if _local(element.tag) != "Attribute":
                continue
            name = _child_text(_first_child(element, "Properties"), "Name")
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
    target = _target_object(object_bytes, request)
    return target if isinstance(target, str) else None


def _default_object_form_error(
    object_bytes: bytes,
    request: AddBoundInputFieldRequest,
) -> str | None:
    target = _target_object(object_bytes, request)
    if isinstance(target, str):
        return target
    properties = _first_child(target, "Properties")
    actual = _child_text(properties, "DefaultObjectForm")
    expected = f"{request.target.object_type}.{request.target.name}.Form.{request.form_name}"
    if actual != expected:
        return (
            f"managed form {request.form_name} is not the explicit default object form; "
            "authoritative Enterprise verification currently opens only the default form"
        )
    return None


def _target_object(
    object_bytes: bytes,
    request: AddBoundInputFieldRequest,
) -> ET.Element | str:
    try:
        root = ET.fromstring(object_bytes)
    except ET.ParseError as exc:
        return f"metadata object is not valid XML: {exc}"
    candidates = [item for item in root.iter() if _local(item.tag) == request.target.object_type]
    if len(candidates) != 1:
        return f"metadata source must contain exactly one {request.target.object_type}"
    target = candidates[0]
    properties = _first_child(target, "Properties")
    if _child_text(properties, "Name") != request.target.name:
        return "metadata source object name does not match the requested target"
    return target


def _form_identity_error(form_bytes: bytes) -> str | None:
    try:
        root = ET.fromstring(form_bytes)
    except ET.ParseError as exc:
        return f"managed-form source is not valid XML: {exc}"
    if _local(root.tag) != "Form":
        return "managed-form source root must be Form"
    base_forms = [element for element in root.iter() if _local(element.tag) == "BaseForm"]
    direct_base_forms = [element for element in list(root) if _local(element.tag) == "BaseForm"]
    if len(base_forms) > 1 or len(base_forms) != len(direct_base_forms):
        return "managed-form source contains invalid BaseForm structure"
    return None


def _controls(form_bytes: bytes) -> tuple[FormControl, ...] | FormFailure:
    root = ET.fromstring(form_bytes)
    result: list[FormControl] = []
    seen: set[str] = set()
    for element in _semantic_form_elements(root):
        name = _element_name(element)
        kind = _local(element.tag)
        if name is None or kind not in _UI_CONTROL_KINDS:
            continue
        key = name.casefold()
        if key in seen:
            return FormFailure(
                FormFailureKind.SOURCE_VALIDATION,
                f"managed-form source contains duplicate named element: {name}",
                Retryability.NEVER,
            )
        seen.add(key)
        result.append(FormControl(name, kind, _child_text(element, "DataPath")))
    return tuple(result)


def _verify_control(
    form_bytes: bytes,
    request: AddBoundInputFieldRequest,
) -> str | None:
    try:
        root = ET.fromstring(form_bytes)
    except ET.ParseError as exc:
        return f"managed-form source is not valid XML: {exc}"
    matches = [
        element
        for element in _semantic_form_elements(root)
        if _local(element.tag) == "InputField"
        and (_element_name(element) or "").casefold() == request.control_name.casefold()
    ]
    if len(matches) != 1:
        return f"managed-form edit must produce exactly one InputField named {request.control_name}"
    actual = _child_text(matches[0], "DataPath")
    if actual != request.data_path:
        return f"managed-form InputField binds to {actual!r}, expected {request.data_path!r}"
    if request.group_name is None:
        return None
    groups = [
        element
        for element in _semantic_form_elements(root)
        if _local(element.tag) == "UsualGroup"
        and (_element_name(element) or "").casefold() == request.group_name.casefold()
    ]
    if len(groups) != 1:
        return f"managed-form edit must produce exactly one UsualGroup named {request.group_name}"
    if not any(element is matches[0] for element in groups[0].iter()):
        return (
            f"managed-form InputField {request.control_name} is not nested inside "
            f"UsualGroup {request.group_name}"
        )
    return None


def _post_edit_error(
    before: bytes,
    after: bytes,
    request: AddBoundInputFieldRequest,
) -> str | None:
    identity_error = _form_identity_error(after)
    if identity_error is not None:
        return identity_error
    semantic_error = _verify_control(after, request)
    if semantic_error is not None:
        return semantic_error
    before_root = ET.fromstring(before)
    after_root = ET.fromstring(after)
    if _base_form_bytes(before_root) != _base_form_bytes(after_root):
        return "form-edit rewrote extension BaseForm snapshot"
    before_named = _named_bytes(before_root)
    after_named = _named_bytes(after_root)
    duplicate_names = _duplicate_named_elements(after_root)
    if duplicate_names:
        return "form-edit produced duplicate named elements: " + ", ".join(duplicate_names)
    missing = sorted(set(before_named) - set(after_named))
    if missing:
        return "form-edit removed existing named elements: " + ", ".join(missing)
    changed = sorted(name for name, old in before_named.items() if after_named.get(name) != old)
    if changed:
        return "form-edit rewrote existing named elements: " + ", ".join(changed)
    added = sorted(set(after_named) - set(before_named))
    allowed_kinds = _allowed_added_element_kinds(request)
    after_kinds = _named_kinds(after_root)
    unrelated = [
        name for name in added if allowed_kinds.get(name.casefold()) != after_kinds.get(name)
    ]
    if unrelated:
        return "form-edit added unrelated named elements: " + ", ".join(unrelated)
    companion_error = _companion_structure_error(after_root, request)
    if companion_error is not None:
        return companion_error
    if not any(name.casefold() == request.control_name.casefold() for name in added):
        return "requested field not added"
    if request.group_name is not None and not any(
        name.casefold() == request.group_name.casefold() for name in added
    ):
        return "requested group not added"
    before_root_child_items = [
        child for child in list(before_root) if _local(child.tag) == "ChildItems"
    ]
    after_root_child_items = [
        child for child in list(after_root) if _local(child.tag) == "ChildItems"
    ]
    if not before_root_child_items and len(after_root_child_items) != 1:
        return "form-edit must create exactly one root ChildItems container"
    if _normalized_form_tree(before_root) != _normalized_form_tree(
        after_root,
        removed_names=frozenset(name.casefold() for name in added),
        drop_empty_root_child_items=not before_root_child_items,
    ):
        return "form-edit changed managed-form structure outside requested additions"
    return None


def _allowed_added_element_kinds(
    request: AddBoundInputFieldRequest,
) -> dict[str, str]:
    result = {
        request.control_name.casefold(): "InputField",
        f"{request.control_name}КонтекстноеМеню".casefold(): "ContextMenu",
        f"{request.control_name}РасширеннаяПодсказка".casefold(): "ExtendedTooltip",
    }
    if request.group_name is not None:
        result.update(
            {
                request.group_name.casefold(): "UsualGroup",
                f"{request.group_name}РасширеннаяПодсказка".casefold(): "ExtendedTooltip",
            }
        )
    return result


def _duplicate_named_elements(root: ET.Element) -> tuple[str, ...]:
    seen: dict[str, str] = {}
    duplicates: set[str] = set()
    for element in _semantic_form_elements(root):
        name = _element_name(element)
        if name is None:
            continue
        key = name.casefold()
        if key in seen:
            duplicates.add(seen[key])
            duplicates.add(name)
        else:
            seen[key] = name
    return tuple(sorted(duplicates, key=str.casefold))


def _companion_structure_error(
    root: ET.Element,
    request: AddBoundInputFieldRequest,
) -> str | None:
    controls = [
        element
        for element in _semantic_form_elements(root)
        if _local(element.tag) == "InputField"
        and (_element_name(element) or "").casefold() == request.control_name.casefold()
    ]
    if len(controls) != 1:
        return f"managed-form edit must produce exactly one InputField named {request.control_name}"
    error = _direct_companion_error(
        controls[0],
        (
            (f"{request.control_name}КонтекстноеМеню", "ContextMenu"),
            (f"{request.control_name}РасширеннаяПодсказка", "ExtendedTooltip"),
        ),
    )
    if error is not None:
        return error
    if request.group_name is None:
        return None
    groups = [
        element
        for element in _semantic_form_elements(root)
        if _local(element.tag) == "UsualGroup"
        and (_element_name(element) or "").casefold() == request.group_name.casefold()
    ]
    if len(groups) != 1:
        return f"managed-form edit must produce exactly one UsualGroup named {request.group_name}"
    return _direct_companion_error(
        groups[0],
        ((f"{request.group_name}РасширеннаяПодсказка", "ExtendedTooltip"),),
    )


def _direct_companion_error(
    parent: ET.Element,
    expected: tuple[tuple[str, str], ...],
) -> str | None:
    direct = [
        (_element_name(child), _local(child.tag))
        for child in list(parent)
        if _element_name(child) is not None
    ]
    for name, kind in expected:
        matches = [
            item
            for item in direct
            if item[0] is not None and item[0].casefold() == name.casefold() and item[1] == kind
        ]
        if len(matches) != 1:
            return f"form-edit companion {name} must be one direct {kind} child"
    return None


def _named_kinds(root: ET.Element) -> dict[str, str]:
    result: dict[str, str] = {}
    for element in _semantic_form_elements(root):
        name = _element_name(element)
        kind = _local(element.tag)
        if name is None or kind in {"Form", "ChildItems"}:
            continue
        result[name] = kind
    return result


def _normalized_form_tree(
    root: ET.Element,
    *,
    removed_names: frozenset[str] = frozenset(),
    drop_empty_root_child_items: bool = False,
) -> bytes:
    normalized = deepcopy(root)

    def prune(parent: ET.Element) -> None:
        for child in list(parent):
            name = _element_name(child)
            if name is not None and name.casefold() in removed_names:
                parent.remove(child)
                continue
            prune(child)

    prune(normalized)
    if drop_empty_root_child_items:
        for child in list(normalized):
            if (
                _local(child.tag) == "ChildItems"
                and not child.attrib
                and len(child) == 0
                and (child.text is None or not child.text.strip())
            ):
                normalized.remove(child)
    for element in normalized.iter():
        if element.text is not None and not element.text.strip():
            element.text = None
        if element.tail is not None and not element.tail.strip():
            element.tail = None
    return bytes(ET.tostring(normalized, encoding="utf-8"))


def _named_bytes(root: ET.Element) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    for element in _semantic_form_elements(root):
        name = _element_name(element)
        if name is None or _local(element.tag) in {"Form", "ChildItems"}:
            continue
        isolated = deepcopy(element)
        isolated.tail = None
        result[name] = ET.tostring(isolated, encoding="utf-8")
    return result


def _semantic_form_elements(root: ET.Element) -> tuple[ET.Element, ...]:
    result: list[ET.Element] = []
    pending = list(reversed(list(root)))
    while pending:
        element = pending.pop()
        if _local(element.tag) == "BaseForm":
            continue
        result.append(element)
        pending.extend(reversed(list(element)))
    return tuple(result)


def _base_form_bytes(root: ET.Element) -> bytes | None:
    matches = [element for element in list(root) if _local(element.tag) == "BaseForm"]
    if not matches:
        return None
    isolated = deepcopy(matches[0])
    isolated.tail = None
    return bytes(ET.tostring(isolated, encoding="utf-8"))


def _element_name(element: ET.Element) -> str | None:
    attribute = element.attrib.get("name") or element.attrib.get("Name")
    if attribute is not None and attribute.strip():
        return attribute.strip()
    return _child_text(element, "Name")


def _first_child(element: ET.Element | None, name: str) -> ET.Element | None:
    if element is None:
        return None
    return next((child for child in element if _local(child.tag) == name), None)


def _child_text(element: ET.Element | None, name: str) -> str | None:
    child = _first_child(element, name)
    if child is None or child.text is None:
        return None
    value = child.text.strip()
    return value or None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _readonly_error(outcome: ProcessOutcome, label: str) -> _ProcessFailure | None:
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


def _mutating_error(
    outcome: ProcessOutcome,
    label: str,
    mutation: MutationState,
) -> _ProcessFailure | None:
    if outcome.cancelled:
        return (
            FormFailureKind.CANCELLED,
            f"{label} was cancelled",
            OperationStatus.CANCELLED,
            Retryability.NEVER,
        )
    if outcome.timed_out:
        retryability = (
            Retryability.AFTER_RECONCILIATION
            if mutation is MutationState.MUTATED
            else Retryability.SAFE
        )
        return (
            FormFailureKind.TIMEOUT,
            f"{label} exceeded its operation time bound",
            OperationStatus.FAILED,
            retryability,
        )
    if not outcome.started or outcome.exit_code != 0:
        return (
            FormFailureKind.EDITOR_FAILED,
            f"{label} failed with exit code {outcome.exit_code}",
            OperationStatus.FAILED,
            Retryability.NEVER,
        )
    return None


def _validation_error(outcome: ProcessOutcome) -> _ProcessFailure | None:
    if not outcome.termination_confirmed:
        return (
            FormFailureKind.VALIDATION_FAILED,
            "form-validate termination is unconfirmed after managed-form mutation",
            OperationStatus.FAILED,
            Retryability.AFTER_RECONCILIATION,
        )
    if outcome.cancelled:
        return (
            FormFailureKind.CANCELLED,
            "form-validate was cancelled after managed-form mutation",
            OperationStatus.CANCELLED,
            Retryability.NEVER,
        )
    if outcome.timed_out:
        return (
            FormFailureKind.TIMEOUT,
            "form-validate exceeded its operation time bound after managed-form mutation",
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


def _diagnostics(label: str, outcome: ProcessOutcome) -> tuple[Diagnostic, ...]:
    diagnostics: list[Diagnostic] = []
    if outcome.stdout.strip():
        diagnostics.append(
            Diagnostic.bounded(
                f"{label}-stdout",
                outcome.stdout.strip(),
                outcome.stdout,
            )
        )
    if outcome.stderr.strip():
        diagnostics.append(
            Diagnostic.bounded(
                f"{label}-stderr",
                outcome.stderr.strip(),
                outcome.stderr,
            )
        )
    return tuple(diagnostics)


def _analysis_failure(
    request: AddBoundInputFieldRequest,
    started: float,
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
        _duration(started),
        request,
        diagnostics=diagnostics,
        failure=FormFailure(kind, message, retryability),
    )


def _edit_failure(
    request: AddBoundInputFieldRequest,
    started: float,
    kind: FormFailureKind,
    message: str,
    *,
    status: OperationStatus = OperationStatus.FAILED,
    retryability: Retryability = Retryability.NEVER,
    mutation_state: MutationState = MutationState.NOT_MUTATED,
    diagnostics: tuple[Diagnostic, ...] = (),
) -> FormEditResult:
    return FormEditResult(
        request.edit_operation,
        status,
        _duration(started),
        request,
        diagnostics=diagnostics,
        failure=FormFailure(kind, message, retryability, mutation_state),
    )


def _attestation_failure(
    request: AddBoundInputFieldRequest,
    started: float,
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
        _duration(started),
        request,
        diagnostics=diagnostics,
        failure=FormFailure(kind, message, retryability),
    )


def _duration(started: float) -> float:
    return max(0.0, perf_counter() - started)


__all__ = ["PinnedFormEditor"]
