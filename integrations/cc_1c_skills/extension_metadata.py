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
from integrations.extension_metadata_policy import (
    ExtensionMetadataBinding,
    ExtensionMetadataPolicyError,
    assess_extension_metadata_representation,
)
from integrations.onec_cli.process import ProcessRequest, ProcessRunner, ProcessStartupError
from tools.metadata import MetadataToolProvenance
from tools.onec import (
    DEFAULT_CONTROLS,
    ConfigurationTarget,
    Diagnostic,
    MutationState,
    OperationControls,
    OperationStatus,
    Retryability,
)

from .catalog import PINNED_REVISION, UPSTREAM_REPOSITORY, SkillCatalog

_CFE_BORROW_SKILL = "cfe-borrow"
_CFE_BORROW_SCRIPT = "scripts/cfe-borrow.ps1"


class ExtensionMetadataMaterializationFailureKind(StrEnum):
    INVALID_REQUEST = "invalid_request"
    SOURCE_VALIDATION = "source_validation"
    BORROW_STARTUP = "borrow_startup"
    BORROW_FAILED = "borrow_failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    UNKNOWN_STATE = "unknown_state"


@dataclass(frozen=True, slots=True)
class ExtensionMetadataMaterializationFailure:
    kind: ExtensionMetadataMaterializationFailureKind
    message: str
    retryability: Retryability
    mutation_state: MutationState = MutationState.NOT_MUTATED

    def __post_init__(self) -> None:
        if not self.message.strip():
            raise ValueError("extension metadata materialization failure message is required")
        if len(self.message) > 4096:
            raise ValueError("extension metadata materialization failure exceeds contract bound")
        if self.kind is ExtensionMetadataMaterializationFailureKind.UNKNOWN_STATE:
            if self.mutation_state is not MutationState.UNKNOWN:
                raise ValueError("unknown materialization requires unknown mutation state")
        elif self.mutation_state is MutationState.UNKNOWN:
            raise ValueError("unknown mutation state requires UNKNOWN_STATE failure")


@dataclass(frozen=True, slots=True)
class ExtensionMetadataMaterializationReceipt:
    binding: ExtensionMetadataBinding
    created: bool
    base_tree_sha256: str
    extension_tree_before_sha256: str
    extension_tree_after_sha256: str
    provenance: MetadataToolProvenance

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
            raise ValueError("materialization created flag must match extension tree mutation")


@dataclass(frozen=True, slots=True)
class ExtensionMetadataMaterializationResult:
    status: OperationStatus
    duration_seconds: float
    target: ConfigurationTarget
    receipt: ExtensionMetadataMaterializationReceipt | None = None
    diagnostics: tuple[Diagnostic, ...] = ()
    failure: ExtensionMetadataMaterializationFailure | None = None

    def __post_init__(self) -> None:
        if self.duration_seconds < 0:
            raise ValueError("materialization duration must be non-negative")
        if self.status is OperationStatus.SUCCEEDED:
            if self.receipt is None or self.failure is not None:
                raise ValueError("successful materialization requires receipt and no failure")
        elif self.failure is None:
            raise ValueError("failed materialization requires structured failure")
        if self.status is OperationStatus.UNKNOWN and (
            self.failure is None
            or self.failure.kind is not ExtensionMetadataMaterializationFailureKind.UNKNOWN_STATE
        ):
            raise ValueError("unknown materialization status requires UNKNOWN_STATE failure")

    @property
    def succeeded(self) -> bool:
        return self.status is OperationStatus.SUCCEEDED


class PinnedExtensionMetadataMaterializer:
    """Materialize adopted metadata only through the pinned cc-1c-skills cfe-borrow tool."""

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
        try:
            script_info = self._script.lstat()
        except OSError as exc:
            raise ValueError(f"pinned cfe-borrow script cannot be inspected: {exc}") from exc
        if stat.S_ISLNK(script_info.st_mode) or not stat.S_ISREG(script_info.st_mode):
            raise ValueError("pinned cfe-borrow script must be a real regular file")
        self._script_identity = (script_info.st_dev, script_info.st_ino, script_info.st_size)
        self._provenance = MetadataToolProvenance(
            repository=UPSTREAM_REPOSITORY,
            revision=PINNED_REVISION,
            skill_id=_CFE_BORROW_SKILL,
            script_path=(skill_dir / resource.path).as_posix(),
            script_sha256=resource.sha256,
        )
        integrity_error = self._script_integrity_error()
        if integrity_error is not None:
            raise ValueError(integrity_error)

    @property
    def provenance(self) -> MetadataToolProvenance:
        return self._provenance

    async def ensure_adopted(
        self,
        target: ConfigurationTarget,
        *,
        preexisting_extensions: tuple[ExistingExtensionInput, ...] = (),
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> ExtensionMetadataMaterializationResult:
        started_at = perf_counter()
        if target.child_path or target.object_type not in {"Catalog", "Document"}:
            return _failure(
                target,
                started_at,
                ExtensionMetadataMaterializationFailureKind.INVALID_REQUEST,
                "cfe-borrow metadata materialization supports top-level Catalog/Document targets only",
                Retryability.NEVER,
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _failure(
                target,
                started_at,
                ExtensionMetadataMaterializationFailureKind.CANCELLED,
                "extension metadata materialization cancelled before source inspection",
                Retryability.NEVER,
                status=OperationStatus.CANCELLED,
            )

        fingerprints = self._fingerprints(target, started_at)
        if isinstance(fingerprints, ExtensionMetadataMaterializationResult):
            return fingerprints
        base_before, extension_before = fingerprints
        try:
            existing = assess_extension_metadata_representation(
                self._base_root,
                self._extension_root,
                target,
                preexisting_extensions=preexisting_extensions,
            )
        except ExtensionMetadataPolicyError as exc:
            if not exc.representation_missing:
                return _failure(
                    target,
                    started_at,
                    ExtensionMetadataMaterializationFailureKind.SOURCE_VALIDATION,
                    str(exc),
                    Retryability.NEVER,
                )
        else:
            return ExtensionMetadataMaterializationResult(
                OperationStatus.SUCCEEDED,
                max(0.0, perf_counter() - started_at),
                target,
                receipt=ExtensionMetadataMaterializationReceipt(
                    existing,
                    False,
                    base_before,
                    extension_before,
                    extension_before,
                    self._provenance,
                ),
            )

        integrity_error = self._script_integrity_error()
        if integrity_error is not None:
            return _failure(
                target,
                started_at,
                ExtensionMetadataMaterializationFailureKind.SOURCE_VALIDATION,
                integrity_error,
                Retryability.NEVER,
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _failure(
                target,
                started_at,
                ExtensionMetadataMaterializationFailureKind.CANCELLED,
                "extension metadata materialization cancelled before cfe-borrow execution",
                Retryability.NEVER,
                status=OperationStatus.CANCELLED,
            )

        request = ProcessRequest(
            executable=self._powershell_executable,
            arguments=(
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
                target.reference,
            ),
            cwd=self._script.parent,
        )
        try:
            outcome = await self._runner.run(request, controls)
        except ProcessStartupError as exc:
            return _failure(
                target,
                started_at,
                ExtensionMetadataMaterializationFailureKind.BORROW_STARTUP,
                f"pinned cfe-borrow could not start: {exc}",
                Retryability.SAFE,
            )
        diagnostics = _process_diagnostics(outcome.stdout, outcome.stderr)
        if not outcome.termination_confirmed:
            return _failure(
                target,
                started_at,
                ExtensionMetadataMaterializationFailureKind.UNKNOWN_STATE,
                "cfe-borrow termination is unconfirmed; task-extension structural state is unknown",
                Retryability.AFTER_RECONCILIATION,
                status=OperationStatus.UNKNOWN,
                mutation_state=MutationState.UNKNOWN,
                diagnostics=diagnostics,
            )

        after = self._fingerprints(target, started_at, diagnostics=diagnostics)
        if isinstance(after, ExtensionMetadataMaterializationResult):
            return after
        base_after, extension_after = after
        observed_mutation = (
            MutationState.MUTATED
            if base_after != base_before or extension_after != extension_before
            else MutationState.NOT_MUTATED
        )
        if base_after != base_before:
            return _failure(
                target,
                started_at,
                ExtensionMetadataMaterializationFailureKind.SOURCE_VALIDATION,
                "cfe-borrow unexpectedly changed logical base source; effective TEST must be rebuilt",
                Retryability.AFTER_RECONCILIATION,
                mutation_state=observed_mutation,
                diagnostics=diagnostics,
            )
        if outcome.cancelled:
            return _failure(
                target,
                started_at,
                ExtensionMetadataMaterializationFailureKind.CANCELLED,
                "cfe-borrow was cancelled",
                (
                    Retryability.AFTER_RECONCILIATION
                    if observed_mutation is MutationState.MUTATED
                    else Retryability.NEVER
                ),
                status=OperationStatus.CANCELLED,
                mutation_state=observed_mutation,
                diagnostics=diagnostics,
            )
        if outcome.timed_out:
            return _failure(
                target,
                started_at,
                ExtensionMetadataMaterializationFailureKind.TIMEOUT,
                "cfe-borrow exceeded its operation time bound",
                (
                    Retryability.AFTER_RECONCILIATION
                    if observed_mutation is MutationState.MUTATED
                    else Retryability.SAFE
                ),
                mutation_state=observed_mutation,
                diagnostics=diagnostics,
            )
        if not outcome.started or outcome.exit_code != 0:
            return _failure(
                target,
                started_at,
                ExtensionMetadataMaterializationFailureKind.BORROW_FAILED,
                f"pinned cfe-borrow failed with exit code {outcome.exit_code}",
                (
                    Retryability.AFTER_RECONCILIATION
                    if observed_mutation is MutationState.MUTATED
                    else Retryability.NEVER
                ),
                mutation_state=observed_mutation,
                diagnostics=diagnostics,
            )
        if extension_after == extension_before:
            return _failure(
                target,
                started_at,
                ExtensionMetadataMaterializationFailureKind.BORROW_FAILED,
                "pinned cfe-borrow reported success without materializing extension source",
                Retryability.NEVER,
                diagnostics=diagnostics,
            )

        try:
            binding = assess_extension_metadata_representation(
                self._base_root,
                self._extension_root,
                target,
                preexisting_extensions=preexisting_extensions,
            )
        except ExtensionMetadataPolicyError as exc:
            return _failure(
                target,
                started_at,
                ExtensionMetadataMaterializationFailureKind.SOURCE_VALIDATION,
                f"cfe-borrow output failed adopted-object attestation: {exc}",
                Retryability.AFTER_RECONCILIATION,
                mutation_state=MutationState.MUTATED,
                diagnostics=diagnostics,
            )
        return ExtensionMetadataMaterializationResult(
            OperationStatus.SUCCEEDED,
            max(0.0, perf_counter() - started_at),
            target,
            receipt=ExtensionMetadataMaterializationReceipt(
                binding,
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
        target: ConfigurationTarget,
        started_at: float,
        *,
        diagnostics: tuple[Diagnostic, ...] = (),
    ) -> tuple[str, str] | ExtensionMetadataMaterializationResult:
        try:
            return (
                source_tree_fingerprint(self._base_root),
                source_tree_fingerprint(self._extension_root),
            )
        except EffectiveConfigurationError as exc:
            return _failure(
                target,
                started_at,
                ExtensionMetadataMaterializationFailureKind.SOURCE_VALIDATION,
                f"cannot attest extension metadata source trees: {exc}",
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
        identity = (info.st_dev, info.st_ino, info.st_size)
        if identity != self._script_identity:
            return "pinned cfe-borrow script file identity changed after materialization"
        digest = hashlib.sha256(data).hexdigest()
        if digest != self._provenance.script_sha256:
            return "pinned cfe-borrow script bytes no longer match the attested SHA-256"
        return None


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
    target: ConfigurationTarget,
    started_at: float,
    kind: ExtensionMetadataMaterializationFailureKind,
    message: str,
    retryability: Retryability,
    *,
    status: OperationStatus = OperationStatus.FAILED,
    mutation_state: MutationState = MutationState.NOT_MUTATED,
    diagnostics: tuple[Diagnostic, ...] = (),
) -> ExtensionMetadataMaterializationResult:
    return ExtensionMetadataMaterializationResult(
        status,
        max(0.0, perf_counter() - started_at),
        target,
        diagnostics=diagnostics,
        failure=ExtensionMetadataMaterializationFailure(
            kind,
            message,
            retryability,
            mutation_state,
        ),
    )


__all__ = [
    "ExtensionMetadataMaterializationFailure",
    "ExtensionMetadataMaterializationFailureKind",
    "ExtensionMetadataMaterializationReceipt",
    "ExtensionMetadataMaterializationResult",
    "PinnedExtensionMetadataMaterializer",
]
