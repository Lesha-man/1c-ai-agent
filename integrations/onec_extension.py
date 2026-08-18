from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from tools.onec import (
    DEFAULT_CONTROLS,
    Capability,
    CapabilityManifest,
    CapabilityName,
    Diagnostic,
    EvidenceKind,
    EvidenceRef,
    FailureKind,
    MutationEffect,
    MutationState,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    Retryability,
    SourcePath,
)

from .onec_cli.process import (
    AsyncOwnedProcessRunner,
    ProcessRequest,
    ProcessRunner,
    ProcessStartupError,
)


@dataclass(frozen=True, slots=True)
class OneCExtensionSettings:
    infobase_path: Path
    source_root: Path
    extension_name: str
    evidence_root: Path
    executable: Path
    disposable_test_infobase: bool = False

    def __post_init__(self) -> None:
        infobase = Path(os.path.abspath(self.infobase_path))
        source = Path(os.path.abspath(self.source_root))
        evidence = Path(os.path.abspath(self.evidence_root))
        executable = Path(os.path.abspath(self.executable))
        name = self.extension_name.strip()
        if not name or not name.replace("_", "a").isalnum() or name[0].isdigit():
            raise ValueError("extension_name must be one non-empty 1C identifier-like value")
        if not isinstance(self.disposable_test_infobase, bool):
            raise TypeError("disposable_test_infobase must be a boolean")
        if not source.is_dir():
            raise ValueError("extension source root is unavailable")
        if not executable.is_file():
            raise ValueError("1C executable is unavailable")
        if evidence == infobase or infobase in evidence.parents:
            raise ValueError("extension evidence root must be outside the infobase")
        object.__setattr__(self, "infobase_path", infobase)
        object.__setattr__(self, "source_root", source)
        object.__setattr__(self, "evidence_root", evidence)
        object.__setattr__(self, "executable", executable)
        object.__setattr__(self, "extension_name", name)


class OneCExtensionAdapter:
    """Typed Designer adapter for one named configuration extension on a disposable TEST."""

    def __init__(
        self,
        settings: OneCExtensionSettings,
        *,
        runner: ProcessRunner | None = None,
    ) -> None:
        self.settings = settings
        self._runner = runner or AsyncOwnedProcessRunner()

    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            (
                Capability(
                    CapabilityName.LOAD_CHANGES,
                    True,
                    MutationEffect.INFOBASE,
                    True,
                    True,
                    True,
                    limitations=(
                        "authorized source scope is accepted; Designer reloads the whole extension",
                    ),
                ),
                Capability(
                    CapabilityName.CHECK_CONFIGURATION,
                    True,
                    MutationEffect.READ_ONLY,
                    False,
                    False,
                    True,
                    limitations=("Designer /CheckConfig restricted to the selected extension",),
                ),
                Capability(
                    CapabilityName.UPDATE_DATABASE,
                    True,
                    MutationEffect.INFOBASE,
                    False,
                    True,
                    True,
                    limitations=(
                        "UpdateDBCfg restricted to the selected extension on disposable TEST",
                    ),
                ),
            )
        )

    async def load_changes(
        self,
        paths: tuple[SourcePath, ...] | list[SourcePath],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        if not self.settings.disposable_test_infobase:
            return _failure(
                CapabilityName.LOAD_CHANGES,
                scope,
                OperationStatus.FAILED,
                FailureKind.INVALID_INPUT,
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
                "extension load is restricted to disposable TEST infobases",
                0.0,
            )
        if not paths:
            return _failure(
                CapabilityName.LOAD_CHANGES,
                scope,
                OperationStatus.FAILED,
                FailureKind.INVALID_INPUT,
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
                "extension load requires at least one authorized source path",
                0.0,
            )
        for path in paths:
            candidate = self.settings.source_root.joinpath(*Path(path.value).parts)
            if not candidate.is_file():
                return _failure(
                    CapabilityName.LOAD_CHANGES,
                    scope,
                    OperationStatus.FAILED,
                    FailureKind.INVALID_INPUT,
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                    "extension load path is absent from the selected extension source: "
                    + path.value,
                    0.0,
                )
        return await self._execute(CapabilityName.LOAD_CHANGES, scope, controls)

    async def reload_source(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        """Reload the complete task-owned extension after a fresh TEST recreation."""

        if not self.settings.disposable_test_infobase:
            return _failure(
                CapabilityName.LOAD_CHANGES,
                OperationScope.full(),
                OperationStatus.FAILED,
                FailureKind.INVALID_INPUT,
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
                "extension reload is restricted to disposable TEST infobases",
                0.0,
            )
        return await self._execute(
            CapabilityName.LOAD_CHANGES,
            OperationScope.full(),
            controls,
        )

    async def check_configuration(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        return await self._execute(
            CapabilityName.CHECK_CONFIGURATION,
            OperationScope.full(),
            controls,
        )

    async def update_database(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        if not self.settings.disposable_test_infobase:
            return _failure(
                CapabilityName.UPDATE_DATABASE,
                OperationScope.full(),
                OperationStatus.FAILED,
                FailureKind.INVALID_INPUT,
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
                "extension UpdateDBCfg is restricted to disposable TEST infobases",
                0.0,
            )
        return await self._execute(
            CapabilityName.UPDATE_DATABASE,
            OperationScope.full(),
            controls,
        )

    async def _execute(
        self,
        operation: CapabilityName,
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[None]:
        started_at = perf_counter()
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return _failure(
                operation,
                scope,
                OperationStatus.CANCELLED,
                FailureKind.CANCELLED,
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
                "extension operation cancelled before process start",
                started_at,
            )
        infobase = self.settings.infobase_path / "1Cv8.1CD"
        if not infobase.is_file():
            return _failure(
                operation,
                scope,
                OperationStatus.FAILED,
                FailureKind.INVALID_INPUT,
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
                "extension operation requires an existing disposable file infobase",
                started_at,
            )
        run_dir = self.settings.evidence_root / f"{operation.value}-{uuid4().hex}"
        try:
            run_dir.mkdir(parents=True)
        except OSError as exc:
            return _failure(
                operation,
                scope,
                OperationStatus.FAILED,
                FailureKind.TOOL_STARTUP,
                Retryability.SAFE,
                MutationState.NOT_MUTATED,
                f"cannot create extension evidence directory: {exc}",
                started_at,
            )
        log_path = run_dir / "onec.log"
        result_path = run_dir / "onec.result"
        try:
            outcome = await self._runner.run(
                ProcessRequest(
                    self.settings.executable,
                    self._arguments(operation, log_path, result_path),
                    cwd=self.settings.source_root,
                ),
                controls,
            )
        except ProcessStartupError as exc:
            return _failure(
                operation,
                scope,
                OperationStatus.FAILED,
                FailureKind.PLATFORM_STARTUP,
                Retryability.SAFE,
                MutationState.NOT_MUTATED,
                f"1C extension Designer process could not start: {exc}",
                started_at,
            )

        evidence = _evidence(run_dir, log_path, result_path)
        mutation_may_have_started = (
            operation
            in {
                CapabilityName.LOAD_CHANGES,
                CapabilityName.UPDATE_DATABASE,
            }
            and outcome.started
        )
        if outcome.cancelled:
            if mutation_may_have_started:
                return _unknown(
                    operation,
                    scope,
                    "extension operation cancelled after process start",
                    started_at,
                    evidence,
                )
            return _failure(
                operation,
                scope,
                OperationStatus.CANCELLED,
                FailureKind.CANCELLED,
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
                "extension operation cancelled",
                started_at,
                evidence=evidence,
            )
        if outcome.timed_out or not outcome.termination_confirmed:
            if mutation_may_have_started:
                return _unknown(
                    operation,
                    scope,
                    "extension operation timed out after process start",
                    started_at,
                    evidence,
                )
            return _failure(
                operation,
                scope,
                OperationStatus.FAILED,
                FailureKind.TIMEOUT,
                Retryability.SAFE,
                MutationState.NOT_MUTATED,
                "extension check timed out",
                started_at,
                evidence=evidence,
            )

        native = _native_result(result_path)
        if outcome.exit_code == 0 and native == 0:
            affected = scope.resources if operation is CapabilityName.LOAD_CHANGES else ()
            return OperationResult(
                operation,
                OperationStatus.SUCCEEDED,
                max(0.0, perf_counter() - started_at),
                scope,
                affected_resources=affected,
                evidence=evidence,
                diagnostics=(
                    Diagnostic.bounded(
                        "onec.extension.target",
                        f"extension={self.settings.extension_name}",
                    ),
                ),
            )

        if mutation_may_have_started:
            return _unknown(
                operation,
                scope,
                "extension Designer mutation did not produce an unambiguous successful result",
                started_at,
                evidence,
            )
        return _failure(
            operation,
            scope,
            OperationStatus.FAILED,
            FailureKind.CONFIGURATION_CHECK,
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
            "Designer extension configuration check failed",
            started_at,
            evidence=evidence,
        )

    def _arguments(
        self,
        operation: CapabilityName,
        log_path: Path,
        result_path: Path,
    ) -> tuple[str, ...]:
        extension = ("-Extension", self.settings.extension_name)
        semantic: tuple[str, ...]
        if operation is CapabilityName.LOAD_CHANGES:
            semantic = (
                "/LoadConfigFromFiles",
                str(self.settings.source_root),
                *extension,
                "-Format",
                "Hierarchical",
            )
        elif operation is CapabilityName.CHECK_CONFIGURATION:
            semantic = ("/CheckConfig", *extension, "-ConfigLogIntegrity", "-Server")
        elif operation is CapabilityName.UPDATE_DATABASE:
            semantic = ("/UpdateDBCfg", *extension)
        else:
            raise ValueError(f"unsupported extension operation: {operation.value}")
        return (
            "DESIGNER",
            "/F",
            str(self.settings.infobase_path),
            *semantic,
            "/Out",
            str(log_path),
            "/DumpResult",
            str(result_path),
            "/DisableStartupDialogs",
        )


def _native_result(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8-sig").strip()
        return int(text) if text else None
    except (OSError, UnicodeError, ValueError):
        return None


def _evidence(
    run_dir: Path,
    log_path: Path,
    result_path: Path,
) -> tuple[EvidenceRef, ...]:
    items: list[EvidenceRef] = []
    for kind, path in (
        (EvidenceKind.NATIVE_RESULT, result_path),
        (EvidenceKind.LOG, log_path),
    ):
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        items.append(
            EvidenceRef(
                f"onec-extension:{run_dir.name}:{path.name}",
                kind,
                str(path),
                hashlib.sha256(raw).hexdigest(),
                "text/plain",
            )
        )
    return tuple(items)


def _unknown(
    operation: CapabilityName,
    scope: OperationScope,
    message: str,
    started_at: float,
    evidence: tuple[EvidenceRef, ...],
) -> OperationResult[None]:
    return OperationResult(
        operation,
        OperationStatus.UNKNOWN,
        max(0.0, perf_counter() - started_at),
        scope,
        evidence=evidence,
        failure=OperationFailure(
            FailureKind.UNKNOWN_STATE,
            message,
            Retryability.AFTER_RECONCILIATION,
            MutationState.UNKNOWN,
        ),
    )


def _failure(
    operation: CapabilityName,
    scope: OperationScope,
    status: OperationStatus,
    kind: FailureKind,
    retryability: Retryability,
    mutation_state: MutationState,
    message: str,
    started_at: float,
    *,
    evidence: tuple[EvidenceRef, ...] = (),
) -> OperationResult[None]:
    duration = started_at if started_at == 0.0 else max(0.0, perf_counter() - started_at)
    return OperationResult(
        operation,
        status,
        duration,
        scope,
        evidence=evidence,
        failure=OperationFailure(kind, message, retryability, mutation_state),
    )


__all__ = ["OneCExtensionAdapter", "OneCExtensionSettings"]
