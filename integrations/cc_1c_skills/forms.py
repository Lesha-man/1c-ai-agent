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
_SCRIPT = {
    _INFO: "scripts/form-info.ps1",
    _EDIT: "scripts/form-edit.ps1",
    _VALIDATE: "scripts/form-validate.ps1",
}
_ProcessFailure = tuple[FormFailureKind, str, OperationStatus, Retryability]


class PinnedFormEditor:
    """Typed root-level InputField editing through the pinned form skill workflow."""

    def __init__(
        self,
        source_root: Path,
        materialized_skills: Path,
        runner: ProcessRunner,
        *,
        powershell_executable: Path = Path("powershell.exe"),
    ) -> None:
        self._root = Path(os.path.abspath(os.fspath(source_root)))
        if not self._root.is_dir():
            raise ValueError("form source_root must be an existing directory")
        self._runner = runner
        self._powershell = powershell_executable
        catalog = SkillCatalog(materialized_skills)
        self._scripts: dict[str, Path] = {}
        self._identities: dict[str, tuple[int, int, int]] = {}
        scripts: list[FormToolScript] = []
        for skill_id, resource_path in _SCRIPT.items():
            loaded = catalog.load(
                skill_id,
                resources=(resource_path,),
                max_context_bytes=1_048_576,
            )
            resource = loaded.resources[0]
            skill_dir = PurePosixPath(loaded.descriptor.source_path).parent
            script = catalog.root.joinpath(*skill_dir.parts, *PurePosixPath(resource.path).parts)
            info = script.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ValueError(f"pinned {skill_id} script must be a real regular file")
            self._scripts[skill_id] = script
            self._identities[skill_id] = (info.st_dev, info.st_ino, info.st_size)
            scripts.append(
                FormToolScript(
                    skill_id,
                    (skill_dir / resource.path).as_posix(),
                    resource.sha256,
                )
            )
        self._provenance = FormToolProvenance(
            UPSTREAM_REPOSITORY,
            PINNED_REVISION,
            tuple(scripts),
        )
        if (error := self._integrity_error()) is not None:
            raise ValueError(error)

    def capabilities(self) -> FormCapabilityManifest:
        error = self._integrity_error()
        available = error is None
        return FormCapabilityManifest(
            tuple(
                FormCapability(
                    operation,
                    available,
                    _SUPPORTED_OBJECT_TYPES if available else (),
                    provenance=self._provenance if available else None,
                    unavailable_reason=error,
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
        if (error := self._preflight(request, require_root=False)) is not None:
            return _analysis_failure(request, started, *error)
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _analysis_failure(
                request,
                started,
                FormFailureKind.CANCELLED,
                "form analysis cancelled before source inspection",
                status=OperationStatus.CANCELLED,
            )
        loaded = self._load_sources(request)
        if isinstance(loaded, FormFailure):
            return _analysis_failure(request, started, loaded.kind, loaded.message)
        form_bytes, object_bytes = loaded
        if (error := _binding_error(object_bytes, request)) is not None:
            return _analysis_failure(request, started, *error)
        controls_found = _controls(form_bytes)
        if isinstance(controls_found, FormFailure):
            return _analysis_failure(
                request,
                started,
                controls_found.kind,
                controls_found.message,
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
        if (error := _readonly_error(outcome, _INFO)) is not None:
            return _analysis_failure(
                request,
                started,
                error[0],
                error[1],
                status=error[2],
                retryability=error[3],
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
                controls_found,
            ),
            diagnostics=diagnostics,
        )

    async def add_bound_input_field(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormEditResult:
        started = perf_counter()
        if (error := self._preflight(request, require_root=True)) is not None:
            return _edit_failure(request, started, *error)
        loaded = self._load_sources(request)
        if isinstance(loaded, FormFailure):
            return _edit_failure(request, started, loaded.kind, loaded.message)
        before, object_bytes = loaded
        if (error := _binding_error(object_bytes, request)) is not None:
            return _edit_failure(request, started, *error)
        existing = _controls(before)
        if isinstance(existing, FormFailure):
            return _edit_failure(request, started, existing.kind, existing.message)
        if any(item.name.casefold() == request.control_name.casefold() for item in existing):
            return _edit_failure(
                request,
                started,
                FormFailureKind.DUPLICATE_CONTROL,
                f"managed-form control already exists: {request.control_name}",
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _edit_failure(
                request,
                started,
                FormFailureKind.CANCELLED,
                "form edit cancelled before upstream mutation",
                status=OperationStatus.CANCELLED,
            )
        if (error := self._integrity_error()) is not None:
            return _edit_failure(
                request,
                started,
                FormFailureKind.SOURCE_VALIDATION,
                error,
            )

        diagnostics: list[Diagnostic] = []
        info = await self._invoke(_INFO, request, controls)
        if isinstance(info, ProcessStartupError):
            return _edit_failure(
                request,
                started,
                FormFailureKind.EDITOR_STARTUP,
                f"pinned form-info could not start: {info}",
                retryability=Retryability.SAFE,
            )
        diagnostics.extend(_diagnostics(_INFO, info))
        if (error := _readonly_error(info, _INFO)) is not None:
            return _edit_failure(
                request,
                started,
                error[0],
                error[1],
                status=error[2],
                retryability=error[3],
                diagnostics=tuple(diagnostics),
            )

        form_path = self._path(form_source_path(request.target, request.form_name))
        with tempfile.TemporaryDirectory(prefix="onec-ai-form-edit-") as temporary:
            change_path = Path(temporary) / "change.json"
            change_path.write_text(
                json.dumps(
                    {"elements": [{"input": request.control_name, "path": request.data_path}]},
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
        mutation = (
            MutationState.MUTATED if before_sha != after_sha else MutationState.NOT_MUTATED
        )
        if (error := _mutating_error(edit, _EDIT, mutation)) is not None:
            return _edit_failure(
                request,
                started,
                error[0],
                error[1],
                status=error[2],
                retryability=error[3],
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
        if (error := _post_edit_error(before, after, request)) is not None:
            return _edit_failure(
                request,
                started,
                FormFailureKind.SOURCE_VALIDATION,
                error,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )

        validate = await self._invoke(_VALIDATE, request, controls)
        if isinstance(validate, ProcessStartupError):
            return _edit_failure(
                request,
                started,
                FormFailureKind.EDITOR_STARTUP,
                f"pinned form-validate could not start after mutation: {validate}",
                retryability=Retryability.AFTER_RECONCILIATION,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )
        diagnostics.extend(_diagnostics(_VALIDATE, validate))
        if (error := _validation_error(validate)) is not None:
            return _edit_failure(
                request,
                started,
                error[0],
                error[1],
                status=error[2],
                retryability=error[3],
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )

        final_info = await self._invoke(_INFO, request, controls)
        if isinstance(final_info, ProcessStartupError):
            return _edit_failure(
                request,
                started,
                FormFailureKind.EDITOR_STARTUP,
                f"pinned form-info could not start after validation: {final_info}",
                retryability=Retryability.AFTER_RECONCILIATION,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )
        diagnostics.extend(_diagnostics(_INFO, final_info))
        if (error := _readonly_error(final_info, _INFO)) is not None:
            return _edit_failure(
                request,
                started,
                error[0],
                error[1],
                retryability=Retryability.AFTER_RECONCILIATION,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )
        if (error := _verify_control(after, request)) is not None:
            return _edit_failure(
                request,
                started,
                FormFailureKind.SOURCE_VALIDATION,
                error,
                mutation_state=MutationState.MUTATED,
                diagnostics=tuple(diagnostics),
            )
        return FormEditResult(
            FormOperationName.ADD_BOUND_INPUT_FIELD,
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
            ),
            diagnostics=tuple(diagnostics),
        )

    async def attest_bound_input_field(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormAttestationResult:
        started = perf_counter()
        if (error := self._preflight(request, require_root=True)) is not None:
            return _attestation_failure(request, started, *error)
        loaded = self._load_sources(request)
        if isinstance(loaded, FormFailure):
            return _attestation_failure(request, started, loaded.kind, loaded.message)
        form_bytes, object_bytes = loaded
        if (error := _binding_error(object_bytes, request)) is not None:
            return _attestation_failure(request, started, *error)
        if (error := _verify_control(form_bytes, request)) is not None:
            return _attestation_failure(
                request,
                started,
                FormFailureKind.SOURCE_VALIDATION,
                error,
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
            if (error := _readonly_error(outcome, skill_id)) is not None:
                kind = (
                    FormFailureKind.VALIDATION_FAILED
                    if skill_id == _VALIDATE
                    else error[0]
                )
                return _attestation_failure(
                    request,
                    started,
                    kind,
                    error[1],
                    status=error[2],
                    retryability=error[3],
                    diagnostics=tuple(diagnostics),
                )
        form_path = self._path(form_source_path(request.target, request.form_name))
        final_bytes = form_path.read_bytes()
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
            ),
            diagnostics=tuple(diagnostics),
        )

    def _preflight(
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
        if (error := self._integrity_error()) is not None:
            return FormFailureKind.SOURCE_VALIDATION, error
        return None

    def _load_sources(
        self,
        request: AddBoundInputFieldRequest,
    ) -> tuple[bytes, bytes] | FormFailure:
        try:
            form_relative = form_source_path(request.target, request.form_name)
            object_relative = object_source_path(request.target)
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
            object_bytes = object_path.read_bytes()
        except (OSError, ValueError) as exc:
            return FormFailure(
                FormFailureKind.SOURCE_VALIDATION,
                f"managed-form source cannot be read safely: {exc}",
                Retryability.NEVER,
            )
        if (error := _object_identity_error(object_bytes, request)) is not None:
            return FormFailure(
                FormFailureKind.SOURCE_VALIDATION,
                error,
                Retryability.NEVER,
            )
        if (error := _form_identity_error(form_bytes)) is not None:
            return FormFailure(
                FormFailureKind.SOURCE_VALIDATION,
                error,
                Retryability.NEVER,
            )
        return form_bytes, object_bytes

    def _path(self, relative: WorkspacePath) -> Path:
        root = self._root.resolve(strict=True)
        target = root.joinpath(*relative.parts)
        resolved = target.resolve(strict=False)
        if resolved != root and root not in resolved.parents:
            raise ValueError("managed-form source path escapes configured source root")
        current = root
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
        return await self._run(skill_id, ("-FormPath", str(form_path)), controls)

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
    root = ET.fromstring(object_bytes)
    wanted = request.attribute_name.casefold()
    matches: list[str] = []
    for element in root.iter():
        if _local(element.tag) != "Attribute":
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
    candidates = [
        item for item in root.iter() if _local(item.tag) == request.target.object_type
    ]
    if len(candidates) != 1:
        return f"metadata source must contain exactly one {request.target.object_type}"
    if _descendant_text(candidates[0], "Name") != request.target.name:
        return "metadata source object name does not match the requested target"
    return None


def _form_identity_error(form_bytes: bytes) -> str | None:
    try:
        root = ET.fromstring(form_bytes)
    except ET.ParseError as exc:
        return f"managed-form source is not valid XML: {exc}"
    return None if _local(root.tag) == "Form" else "managed-form source root must be Form"


def _controls(form_bytes: bytes) -> tuple[FormControl, ...] | FormFailure:
    root = ET.fromstring(form_bytes)
    ignored = {"Form", "ChildItems", "ContextMenu", "ExtendedTooltip", "AutoCommandBar"}
    result: list[FormControl] = []
    seen: set[str] = set()
    for element in root.iter():
        name = _element_name(element)
        kind = _local(element.tag)
        if name is None or kind in ignored:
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
        item
        for item in root.iter()
        if _local(item.tag) == "InputField"
        and (_element_name(item) or "").casefold() == request.control_name.casefold()
    ]
    if len(matches) != 1:
        return f"managed-form edit must produce exactly one InputField named {request.control_name}"
    actual = _child_text(matches[0], "DataPath")
    if actual != request.data_path:
        return f"managed-form InputField binds to {actual!r}, expected {request.data_path!r}"
    return None


def _post_edit_error(
    before: bytes,
    after: bytes,
    request: AddBoundInputFieldRequest,
) -> str | None:
    if (error := _verify_control(after, request)) is not None:
        return error
    before_named = _named_bytes(ET.fromstring(before))
    after_named = _named_bytes(ET.fromstring(after))
    missing = sorted(set(before_named) - set(after_named))
    if missing:
        return "form-edit removed existing named elements: " + ", ".join(missing)
    changed = sorted(
        name for name, old in before_named.items() if after_named.get(name) != old
    )
    if changed:
        return "form-edit rewrote existing named elements: " + ", ".join(changed)
    added = sorted(set(after_named) - set(before_named))
    wanted = request.control_name.casefold()
    unrelated = [name for name in added if not name.casefold().startswith(wanted)]
    if unrelated:
        return "form-edit added unrelated named elements: " + ", ".join(unrelated)
    if any(name.casefold() == wanted for name in added):
        return None
    return "requested field not added"


def _named_bytes(root: ET.Element) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    for element in root.iter():
        name = _element_name(element)
        if name is None or _local(element.tag) in {"Form", "ChildItems"}:
            continue
        isolated = deepcopy(element)
        isolated.tail = None
        result[name] = ET.tostring(isolated, encoding="utf-8")
    return result


def _element_name(element: ET.Element) -> str | None:
    attribute = element.attrib.get("name") or element.attrib.get("Name")
    if attribute and attribute.strip():
        return attribute.strip()
    return _child_text(element, "Name")


def _child_text(element: ET.Element, name: str) -> str | None:
    for child in element:
        if _local(child.tag) == name and child.text and child.text.strip():
            return child.text.strip()
    return None


def _descendant_text(element: ET.Element, name: str) -> str | None:
    for child in element.iter():
        if _local(child.tag) == name and child.text and child.text.strip():
            return child.text.strip()
    return None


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
        retry = (
            Retryability.AFTER_RECONCILIATION
            if mutation is MutationState.MUTATED
            else Retryability.SAFE
        )
        return (
            FormFailureKind.TIMEOUT,
            f"{label} exceeded its operation time bound",
            OperationStatus.FAILED,
            retry,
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
            "form-validate termination is unconfirmed",
            OperationStatus.FAILED,
            Retryability.AFTER_RECONCILIATION,
        )
    if outcome.cancelled:
        return (
            FormFailureKind.CANCELLED,
            "form-validate was cancelled",
            OperationStatus.CANCELLED,
            Retryability.NEVER,
        )
    if outcome.timed_out:
        return (
            FormFailureKind.TIMEOUT,
            "form-validate timed out",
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
    values: list[Diagnostic] = []
    if outcome.stdout.strip():
        values.append(
            Diagnostic.bounded(
                f"{label}-stdout",
                outcome.stdout.strip(),
                outcome.stdout,
            )
        )
    if outcome.stderr.strip():
        values.append(
            Diagnostic.bounded(
                f"{label}-stderr",
                outcome.stderr.strip(),
                outcome.stderr,
            )
        )
    return tuple(values)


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
        FormOperationName.ADD_BOUND_INPUT_FIELD,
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
