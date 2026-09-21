from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from time import perf_counter

from integrations.effective_configuration import (
    EffectiveConfigurationError,
    ExistingExtensionInput,
    source_tree_fingerprint,
)
from integrations.extension_form_target import (
    ExtensionFormTargetBinding,
    assert_materialized_form_binding,
    assess_extension_form_target,
)
from integrations.form_extension_policy import (
    FormExtensionEvidence,
    FormExtensionPolicyError,
    assess_form_extension_representation,
)
from integrations.onec_cli.process import ProcessRequest, ProcessRunner, ProcessStartupError
from tools.forms import FormToolProvenance, FormToolScript, form_source_path
from tools.onec import (
    DEFAULT_CONTROLS,
    Diagnostic,
    MutationState,
    OperationControls,
    OperationStatus,
    Retryability,
    SourcePath,
)

from .catalog import PINNED_REVISION, UPSTREAM_REPOSITORY, SkillCatalog

_CFE_BORROW_SKILL = "cfe-borrow"
_CFE_BORROW_SCRIPT = "scripts/cfe-borrow.ps1"


class ExtensionFormMaterializationFailureKind(StrEnum):
    INVALID_REQUEST = "invalid_request"
    SOURCE_VALIDATION = "source_validation"
    BORROW_STARTUP = "borrow_startup"
    BORROW_FAILED = "borrow_failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    UNKNOWN_STATE = "unknown_state"


@dataclass(frozen=True, slots=True)
class ExtensionFormMaterializationFailure:
    kind: ExtensionFormMaterializationFailureKind
    message: str
    retryability: Retryability
    mutation_state: MutationState = MutationState.NOT_MUTATED

    def __post_init__(self) -> None:
        if not self.message.strip():
            raise ValueError("extension form materialization failure message is required")
        if len(self.message) > 4096:
            raise ValueError("extension form materialization failure exceeds contract bound")
        if self.kind is ExtensionFormMaterializationFailureKind.UNKNOWN_STATE:
            if self.mutation_state is not MutationState.UNKNOWN:
                raise ValueError("unknown form materialization requires unknown mutation state")
        elif self.mutation_state is MutationState.UNKNOWN:
            raise ValueError("unknown mutation state requires UNKNOWN_STATE failure")


@dataclass(frozen=True, slots=True)
class ExtensionFormMaterializationReceipt:
    binding: ExtensionFormTargetBinding
    representation: FormExtensionEvidence
    created: bool
    base_tree_sha256: str
    extension_tree_before_sha256: str
    extension_tree_after_sha256: str
    provenance: FormToolProvenance

    def __post_init__(self) -> None:
        for field_name in (
            "base_tree_sha256",
            "extension_tree_before_sha256",
            "extension_tree_after_sha256",
        ):
            value = getattr(self, field_name)
            if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
                raise ValueError(f"{field_name} must be a lowercase SHA-256")
        changed = self.extension_tree_before_sha256 != self.extension_tree_after_sha256
        if self.created != changed:
            raise ValueError("form materialization created flag must match extension tree mutation")


@dataclass(frozen=True, slots=True)
class ExtensionFormMaterializationResult:
    status: OperationStatus
    duration_seconds: float
    binding: ExtensionFormTargetBinding
    receipt: ExtensionFormMaterializationReceipt | None = None
    diagnostics: tuple[Diagnostic, ...] = ()
    failure: ExtensionFormMaterializationFailure | None = None

    def __post_init__(self) -> None:
        if self.duration_seconds < 0:
            raise ValueError("form materialization duration must be non-negative")
        if self.status is OperationStatus.SUCCEEDED:
            if self.receipt is None or self.failure is not None:
                raise ValueError("successful form materialization requires receipt and no failure")
        elif self.failure is None:
            raise ValueError("failed form materialization requires structured failure")
        if self.status is OperationStatus.UNKNOWN and (
            self.failure is None
            or self.failure.kind is not ExtensionFormMaterializationFailureKind.UNKNOWN_STATE
        ):
            raise ValueError("unknown form materialization status requires UNKNOWN_STATE failure")

    @property
    def succeeded(self) -> bool:
        return self.status is OperationStatus.SUCCEEDED


class PinnedExtensionFormMaterializer:
    """Adopt one durably bound managed form only through pinned cc-1c-skills cfe-borrow."""

    def __init__(
        self,
        base_root: Path,
        extension_root: Path,
        materialized_skills: Path,
        runner: ProcessRunner,
        *,
        powershell_executable: Path = Path("powershell.exe"),
    ) -> None:
        self._base_root = _existing_root(base_root, "logical base")
        self._extension_root = _existing_root(extension_root, "task extension")
        if _paths_overlap(self._base_root, self._extension_root):
            raise ValueError("logical base and task extension roots must not overlap")
        self._runner = runner
        self._powershell_executable = powershell_executable
        catalog = SkillCatalog(materialized_skills)
        loaded = catalog.load(
            _CFE_BORROW_SKILL,
            resources=(_CFE_BORROW_SCRIPT,),
            max_context_bytes=512 * 1024,
        )
        resource = loaded.resources[0]
        skill_dir = PurePosixPath(loaded.descriptor.source_path).parent
        self._script = catalog.root.joinpath(
            *skill_dir.parts,
            *PurePosixPath(resource.path).parts,
        )
        info = self._script.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ValueError("pinned cfe-borrow script must be a real regular file")
        self._script_identity = (info.st_dev, info.st_ino, info.st_size)
        self._provenance = FormToolProvenance(
            UPSTREAM_REPOSITORY,
            PINNED_REVISION,
            (
                FormToolScript(
                    _CFE_BORROW_SKILL,
                    (skill_dir / resource.path).as_posix(),
                    resource.sha256,
                ),
            ),
        )
        integrity = self._script_integrity_error()
        if integrity is not None:
            raise ValueError(integrity)

    @property
    def provenance(self) -> FormToolProvenance:
        return self._provenance

    async def ensure_adopted(
        self,
        binding: ExtensionFormTargetBinding,
        *,
        preexisting_extensions: tuple[ExistingExtensionInput, ...] = (),
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> ExtensionFormMaterializationResult:
        started = perf_counter()
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _failure(
                binding,
                started,
                ExtensionFormMaterializationFailureKind.CANCELLED,
                "extension form materialization cancelled before source inspection",
                Retryability.NEVER,
                status=OperationStatus.CANCELLED,
            )
        fingerprints = self._fingerprints(binding, started)
        if isinstance(fingerprints, ExtensionFormMaterializationResult):
            return fingerprints
        base_before, extension_before = fingerprints

        assessment = assess_extension_form_target(
            self._base_root,
            self._extension_root,
            binding.target,
            binding.form_name,
            preexisting_extensions=preexisting_extensions,
        )
        if not assessment.supported or assessment.binding is None:
            return _failure(
                binding,
                started,
                ExtensionFormMaterializationFailureKind.SOURCE_VALIDATION,
                assessment.reason,
                Retryability.NEVER,
            )
        try:
            _assert_same_binding(binding, assessment.binding)
        except FormExtensionPolicyError as exc:
            return _failure(
                binding,
                started,
                ExtensionFormMaterializationFailureKind.SOURCE_VALIDATION,
                str(exc),
                Retryability.NEVER,
            )
        if assessment.representation_present:
            try:
                representation = assess_form_extension_representation(
                    self._base_root,
                    self._extension_root,
                    _form_module_source(binding),
                )
            except FormExtensionPolicyError as exc:
                return _failure(
                    binding,
                    started,
                    ExtensionFormMaterializationFailureKind.SOURCE_VALIDATION,
                    str(exc),
                    Retryability.NEVER,
                )
            return ExtensionFormMaterializationResult(
                OperationStatus.SUCCEEDED,
                max(0.0, perf_counter() - started),
                binding,
                receipt=ExtensionFormMaterializationReceipt(
                    binding,
                    representation,
                    False,
                    base_before,
                    extension_before,
                    extension_before,
                    self._provenance,
                ),
            )

        integrity = self._script_integrity_error()
        if integrity is not None:
            return _failure(
                binding,
                started,
                ExtensionFormMaterializationFailureKind.SOURCE_VALIDATION,
                integrity,
                Retryability.NEVER,
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _failure(
                binding,
                started,
                ExtensionFormMaterializationFailureKind.CANCELLED,
                "extension form materialization cancelled before cfe-borrow execution",
                Retryability.NEVER,
                status=OperationStatus.CANCELLED,
            )
        request = ProcessRequest(
            self._powershell_executable,
            (
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(self._script),
                "-ExtensionPath",
                str(self._extension_root),
                "-ConfigPath",
                str(self._base_root),
                "-Object",
                f"{binding.target.reference}.Form.{binding.form_name}",
                "-BorrowMainAttribute",
                "Form",
            ),
            cwd=self._script.parent,
        )
        try:
            outcome = await self._runner.run(request, controls)
        except ProcessStartupError as exc:
            return _failure(
                binding,
                started,
                ExtensionFormMaterializationFailureKind.BORROW_STARTUP,
                f"pinned cfe-borrow could not start: {exc}",
                Retryability.SAFE,
            )
        diagnostics = _process_diagnostics(outcome.stdout, outcome.stderr)
        if not outcome.termination_confirmed:
            return _failure(
                binding,
                started,
                ExtensionFormMaterializationFailureKind.UNKNOWN_STATE,
                "cfe-borrow termination is unconfirmed; task-extension form state is unknown",
                Retryability.AFTER_RECONCILIATION,
                status=OperationStatus.UNKNOWN,
                mutation_state=MutationState.UNKNOWN,
                diagnostics=diagnostics,
            )
        after = self._fingerprints(binding, started, diagnostics=diagnostics)
        if isinstance(after, ExtensionFormMaterializationResult):
            return after
        base_after, extension_after = after
        observed = (
            MutationState.MUTATED
            if base_after != base_before or extension_after != extension_before
            else MutationState.NOT_MUTATED
        )
        if base_after != base_before:
            return _failure(
                binding,
                started,
                ExtensionFormMaterializationFailureKind.SOURCE_VALIDATION,
                "cfe-borrow unexpectedly changed logical base source; TEST must be reconciled",
                Retryability.AFTER_RECONCILIATION,
                mutation_state=observed,
                diagnostics=diagnostics,
            )
        if outcome.cancelled:
            return _failure(
                binding,
                started,
                ExtensionFormMaterializationFailureKind.CANCELLED,
                "cfe-borrow was cancelled",
                Retryability.AFTER_RECONCILIATION
                if observed is MutationState.MUTATED
                else Retryability.NEVER,
                status=OperationStatus.CANCELLED,
                mutation_state=observed,
                diagnostics=diagnostics,
            )
        if outcome.timed_out:
            return _failure(
                binding,
                started,
                ExtensionFormMaterializationFailureKind.TIMEOUT,
                "cfe-borrow exceeded its operation time bound",
                Retryability.AFTER_RECONCILIATION
                if observed is MutationState.MUTATED
                else Retryability.SAFE,
                mutation_state=observed,
                diagnostics=diagnostics,
            )
        if not outcome.started or outcome.exit_code != 0:
            return _failure(
                binding,
                started,
                ExtensionFormMaterializationFailureKind.BORROW_FAILED,
                f"pinned cfe-borrow failed with exit code {outcome.exit_code}",
                Retryability.AFTER_RECONCILIATION
                if observed is MutationState.MUTATED
                else Retryability.NEVER,
                mutation_state=observed,
                diagnostics=diagnostics,
            )
        if extension_after == extension_before:
            return _failure(
                binding,
                started,
                ExtensionFormMaterializationFailureKind.BORROW_FAILED,
                "pinned cfe-borrow reported success without materializing extension form source",
                Retryability.NEVER,
                diagnostics=diagnostics,
            )
        final_assessment = assess_extension_form_target(
            self._base_root,
            self._extension_root,
            binding.target,
            binding.form_name,
            preexisting_extensions=preexisting_extensions,
        )
        if (
            not final_assessment.supported
            or not final_assessment.representation_present
            or final_assessment.binding is None
        ):
            return _failure(
                binding,
                started,
                ExtensionFormMaterializationFailureKind.SOURCE_VALIDATION,
                "cfe-borrow output failed adopted-form policy attestation: "
                + final_assessment.reason,
                Retryability.AFTER_RECONCILIATION,
                mutation_state=MutationState.MUTATED,
                diagnostics=diagnostics,
            )
        try:
            _assert_same_binding(binding, final_assessment.binding)
            representation = assess_form_extension_representation(
                self._base_root,
                self._extension_root,
                _form_module_source(binding),
            )
            assert_materialized_form_binding(
                binding,
                base_representation_sha256=representation.base_representation_sha256,
                base_form_uuid=representation.base_form_uuid,
            )
        except FormExtensionPolicyError as exc:
            return _failure(
                binding,
                started,
                ExtensionFormMaterializationFailureKind.SOURCE_VALIDATION,
                f"cfe-borrow output disagrees with durable form binding: {exc}",
                Retryability.AFTER_RECONCILIATION,
                mutation_state=MutationState.MUTATED,
                diagnostics=diagnostics,
            )
        return ExtensionFormMaterializationResult(
            OperationStatus.SUCCEEDED,
            max(0.0, perf_counter() - started),
            binding,
            receipt=ExtensionFormMaterializationReceipt(
                binding,
                representation,
                True,
                base_before,
                extension_before,
                extension_after,
                self._provenance,
            ),
            diagnostics=diagnostics,
        )

    def _fingerprints(
        self,
        binding: ExtensionFormTargetBinding,
        started: float,
        *,
        diagnostics: tuple[Diagnostic, ...] = (),
    ) -> tuple[str, str] | ExtensionFormMaterializationResult:
        try:
            return (
                source_tree_fingerprint(self._base_root),
                source_tree_fingerprint(self._extension_root),
            )
        except EffectiveConfigurationError as exc:
            return _failure(
                binding,
                started,
                ExtensionFormMaterializationFailureKind.SOURCE_VALIDATION,
                f"cannot attest extension form source trees: {exc}",
                Retryability.NEVER,
                diagnostics=diagnostics,
            )

    def _script_integrity_error(self) -> str | None:
        try:
            info = self._script.lstat()
            data = self._script.read_bytes()
        except OSError as exc:
            return f"pinned cfe-borrow script cannot be re-attested: {exc}"
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return "pinned cfe-borrow script is no longer a real regular file"
        if (info.st_dev, info.st_ino, info.st_size) != self._script_identity:
            return "pinned cfe-borrow script file identity changed after materializer construction"
        if hashlib.sha256(data).hexdigest() != self._provenance.scripts[0].script_sha256:
            return "pinned cfe-borrow script bytes no longer match the attested SHA-256"
        return None


def _assert_same_binding(
    expected: ExtensionFormTargetBinding,
    actual: ExtensionFormTargetBinding,
) -> None:
    if expected.identity_sha256 != actual.identity_sha256:
        raise FormExtensionPolicyError(
            "current logical-base managed form no longer matches its durable policy binding"
        )


def _form_module_source(binding: ExtensionFormTargetBinding) -> SourcePath:
    path = form_source_path(binding.target, binding.form_name).value
    return SourcePath(path.removesuffix("Form.xml") + "Form/Module.bsl")


def _existing_root(path: Path, label: str) -> Path:
    root = Path(os.path.abspath(os.fspath(path)))
    try:
        info = root.lstat()
    except OSError as exc:
        raise ValueError(f"{label} root is unavailable: {exc}") from exc
    reparse = bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or reparse:
        raise ValueError(f"{label} root must be a real directory")
    return root


def _paths_overlap(left: Path, right: Path) -> bool:
    try:
        return left == right or left in right.parents or right in left.parents
    except RuntimeError:
        return True


def _process_diagnostics(stdout: str, stderr: str) -> tuple[Diagnostic, ...]:
    diagnostics: list[Diagnostic] = []
    if stdout.strip():
        diagnostics.append(Diagnostic.bounded("cfe-borrow-stdout", "cfe-borrow stdout", stdout))
    if stderr.strip():
        diagnostics.append(Diagnostic.bounded("cfe-borrow-stderr", "cfe-borrow stderr", stderr))
    return tuple(diagnostics)


def _failure(
    binding: ExtensionFormTargetBinding,
    started: float,
    kind: ExtensionFormMaterializationFailureKind,
    message: str,
    retryability: Retryability,
    *,
    status: OperationStatus = OperationStatus.FAILED,
    mutation_state: MutationState = MutationState.NOT_MUTATED,
    diagnostics: tuple[Diagnostic, ...] = (),
) -> ExtensionFormMaterializationResult:
    return ExtensionFormMaterializationResult(
        status,
        max(0.0, perf_counter() - started),
        binding,
        diagnostics=diagnostics,
        failure=ExtensionFormMaterializationFailure(
            kind,
            message,
            retryability,
            mutation_state,
        ),
    )


__all__ = [
    "ExtensionFormMaterializationFailure",
    "ExtensionFormMaterializationFailureKind",
    "ExtensionFormMaterializationReceipt",
    "ExtensionFormMaterializationResult",
    "PinnedExtensionFormMaterializer",
]
