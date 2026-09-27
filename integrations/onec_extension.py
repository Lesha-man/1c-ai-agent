from __future__ import annotations

import hashlib
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import cast
from uuid import uuid4

from tools.metadata import metadata_root_source_path
from tools.onec import (
    DEFAULT_CONTROLS,
    MAX_DIAGNOSTIC_RAW_CHARS,
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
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
    ResourceKind,
    ResourceRef,
    Retryability,
    ScopeKind,
    SourcePath,
)

from .onec_cli.check_profile import ConfigurationCheckProfile
from .onec_cli.process import (
    AsyncOwnedProcessRunner,
    ProcessOutcome,
    ProcessRequest,
    ProcessRunner,
    ProcessStartupError,
)

_CONFIGURATION_RESOURCE = ResourceRef(ResourceKind.CONFIGURATION, "infobase-configuration")


@dataclass(frozen=True, slots=True)
class OneCExtensionSettings:
    infobase_path: Path
    source_root: Path
    extension_name: str
    evidence_root: Path
    executable: Path
    disposable_test_infobase: bool = False
    configuration_check_profile: ConfigurationCheckProfile = ConfigurationCheckProfile.STRICT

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
        if not isinstance(self.configuration_check_profile, ConfigurationCheckProfile):
            raise TypeError("configuration_check_profile must be a ConfigurationCheckProfile")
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
                    CapabilityName.DUMP_OBJECTS,
                    True,
                    MutationEffect.WORKSPACE,
                    True,
                    True,
                    True,
                    limitations=(
                        "authoritative targeted Designer re-dump of the selected extension",
                    ),
                ),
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

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        """Authoritatively re-dump exact metadata roots from the selected TEST extension."""

        started_at = perf_counter()
        if not self.settings.disposable_test_infobase:
            return cast(
                OperationResult[tuple[SourcePath, ...]],
                _failure(
                    CapabilityName.DUMP_OBJECTS,
                    scope,
                    OperationStatus.FAILED,
                    FailureKind.INVALID_INPUT,
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                    "extension dump is restricted to disposable TEST infobases",
                    0.0,
                ),
            )
        requested = tuple(targets)
        if not requested or any(target.child_path for target in requested):
            return cast(
                OperationResult[tuple[SourcePath, ...]],
                _failure(
                    CapabilityName.DUMP_OBJECTS,
                    scope,
                    OperationStatus.FAILED,
                    FailureKind.INVALID_INPUT,
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                    "extension dump requires one or more top-level metadata targets",
                    0.0,
                ),
            )
        target_resources = tuple(ResourceRef.from_target(target) for target in requested)
        if scope.kind is not ScopeKind.PARTIAL or scope.resources != target_resources:
            return cast(
                OperationResult[tuple[SourcePath, ...]],
                _failure(
                    CapabilityName.DUMP_OBJECTS,
                    scope,
                    OperationStatus.FAILED,
                    FailureKind.INVALID_INPUT,
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                    "extension dump scope must match the exact requested metadata targets",
                    0.0,
                ),
            )
        references = tuple(target.reference for target in requested)
        if len(set(references)) != len(references):
            return cast(
                OperationResult[tuple[SourcePath, ...]],
                _failure(
                    CapabilityName.DUMP_OBJECTS,
                    scope,
                    OperationStatus.FAILED,
                    FailureKind.INVALID_INPUT,
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                    "extension dump targets must be unique",
                    0.0,
                ),
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return cast(
                OperationResult[tuple[SourcePath, ...]],
                _failure(
                    CapabilityName.DUMP_OBJECTS,
                    scope,
                    OperationStatus.CANCELLED,
                    FailureKind.CANCELLED,
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                    "extension dump cancelled before process start",
                    started_at,
                ),
            )
        infobase = self.settings.infobase_path / "1Cv8.1CD"
        if not infobase.is_file():
            return cast(
                OperationResult[tuple[SourcePath, ...]],
                _failure(
                    CapabilityName.DUMP_OBJECTS,
                    scope,
                    OperationStatus.FAILED,
                    FailureKind.INVALID_INPUT,
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                    "extension dump requires an existing disposable file infobase",
                    started_at,
                ),
            )
        run_dir = self.settings.evidence_root / f"dump_objects-{uuid4().hex}"
        try:
            run_dir.mkdir(parents=True)
            list_path = run_dir / "dump-objects.txt"
            list_path.write_bytes(("\ufeff" + "\r\n".join(references) + "\r\n").encode("utf-8"))
        except OSError as exc:
            return cast(
                OperationResult[tuple[SourcePath, ...]],
                _failure(
                    CapabilityName.DUMP_OBJECTS,
                    scope,
                    OperationStatus.FAILED,
                    FailureKind.TOOL_STARTUP,
                    Retryability.SAFE,
                    MutationState.NOT_MUTATED,
                    f"cannot prepare extension dump evidence: {exc}",
                    started_at,
                ),
            )
        log_path = run_dir / "onec.log"
        result_path = run_dir / "onec.result"
        source_paths = tuple(
            SourcePath(metadata_root_source_path(target).value) for target in requested
        )
        try:
            outcome = await self._runner.run(
                ProcessRequest(
                    self.settings.executable,
                    (
                        "DESIGNER",
                        "/F",
                        str(self.settings.infobase_path),
                        "/DumpConfigToFiles",
                        str(self.settings.source_root),
                        "-Extension",
                        self.settings.extension_name,
                        "-listFile",
                        str(list_path),
                        "-Format",
                        "Hierarchical",
                        "/Out",
                        str(log_path),
                        "/DumpResult",
                        str(result_path),
                        "/DisableStartupDialogs",
                    ),
                    cwd=self.settings.source_root,
                ),
                controls,
            )
        except ProcessStartupError as exc:
            return cast(
                OperationResult[tuple[SourcePath, ...]],
                _failure(
                    CapabilityName.DUMP_OBJECTS,
                    scope,
                    OperationStatus.FAILED,
                    FailureKind.PLATFORM_STARTUP,
                    Retryability.SAFE,
                    MutationState.NOT_MUTATED,
                    f"1C extension dump process could not start: {exc}",
                    started_at,
                ),
            )

        evidence = _evidence(run_dir, log_path, result_path)
        diagnostics = _process_diagnostics(outcome, log_path)
        if outcome.cancelled:
            if outcome.started:
                return cast(
                    OperationResult[tuple[SourcePath, ...]],
                    _unknown(
                        CapabilityName.DUMP_OBJECTS,
                        scope,
                        "extension dump cancelled after process start",
                        started_at,
                        evidence,
                    ),
                )
            return cast(
                OperationResult[tuple[SourcePath, ...]],
                _failure(
                    CapabilityName.DUMP_OBJECTS,
                    scope,
                    OperationStatus.CANCELLED,
                    FailureKind.CANCELLED,
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                    "extension dump cancelled",
                    started_at,
                    evidence=evidence,
                ),
            )
        if outcome.timed_out or not outcome.termination_confirmed:
            if outcome.started:
                return cast(
                    OperationResult[tuple[SourcePath, ...]],
                    _unknown(
                        CapabilityName.DUMP_OBJECTS,
                        scope,
                        "extension dump timed out after process start",
                        started_at,
                        evidence,
                    ),
                )
            return cast(
                OperationResult[tuple[SourcePath, ...]],
                _failure(
                    CapabilityName.DUMP_OBJECTS,
                    scope,
                    OperationStatus.FAILED,
                    FailureKind.TIMEOUT,
                    Retryability.SAFE,
                    MutationState.NOT_MUTATED,
                    "extension dump timed out before process start",
                    started_at,
                    evidence=evidence,
                ),
            )

        native = _native_result(result_path)
        if outcome.exit_code == 0 and native == 0:
            dumped_evidence: list[EvidenceRef] = []
            for source_path in source_paths:
                candidate = self.settings.source_root.joinpath(*Path(source_path.value).parts)
                try:
                    raw = candidate.read_bytes()
                except OSError:
                    return cast(
                        OperationResult[tuple[SourcePath, ...]],
                        _unknown(
                            CapabilityName.DUMP_OBJECTS,
                            scope,
                            "extension Designer reported success but an exact dumped source is unavailable",
                            started_at,
                            evidence,
                        ),
                    )
                dumped_evidence.append(
                    EvidenceRef(
                        f"onec-extension:{run_dir.name}:source:{source_path.value}",
                        EvidenceKind.SOURCE_DUMP,
                        str(candidate),
                        hashlib.sha256(raw).hexdigest(),
                        "application/xml",
                    )
                )
            return OperationResult(
                CapabilityName.DUMP_OBJECTS,
                OperationStatus.SUCCEEDED,
                max(0.0, perf_counter() - started_at),
                scope,
                value=source_paths,
                affected_resources=scope.resources,
                evidence=(*evidence, *dumped_evidence),
                diagnostics=(
                    Diagnostic.bounded(
                        "onec.extension.target",
                        f"extension={self.settings.extension_name}; targets={','.join(references)}",
                    ),
                ),
            )

        if outcome.started:
            return cast(
                OperationResult[tuple[SourcePath, ...]],
                _unknown(
                    CapabilityName.DUMP_OBJECTS,
                    scope,
                    "extension Designer dump did not produce an unambiguous successful result",
                    started_at,
                    evidence,
                    diagnostics=diagnostics,
                ),
            )
        return cast(
            OperationResult[tuple[SourcePath, ...]],
            _failure(
                CapabilityName.DUMP_OBJECTS,
                scope,
                OperationStatus.FAILED,
                FailureKind.DUMP,
                Retryability.SAFE,
                MutationState.NOT_MUTATED,
                "Designer extension dump failed before source mutation",
                started_at,
                evidence=evidence,
            ),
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
        diagnostics = _process_diagnostics(outcome, log_path)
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
                    diagnostics=diagnostics,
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
                diagnostics=diagnostics,
            )
        if outcome.timed_out or not outcome.termination_confirmed:
            if mutation_may_have_started:
                return _unknown(
                    operation,
                    scope,
                    "extension operation timed out after process start",
                    started_at,
                    evidence,
                    diagnostics=diagnostics,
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
                diagnostics=diagnostics,
            )

        native = _native_result(result_path)
        if outcome.exit_code == 0 and native == 0:
            return OperationResult(
                operation,
                OperationStatus.SUCCEEDED,
                max(0.0, perf_counter() - started_at),
                scope,
                affected_resources=_mutation_resources(operation, scope),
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
                diagnostics=diagnostics,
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
            diagnostics=diagnostics,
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
            semantic = (
                "/CheckConfig",
                *extension,
                *self.settings.configuration_check_profile.arguments,
            )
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


def _mutation_resources(
    operation: CapabilityName,
    scope: OperationScope,
) -> tuple[ResourceRef, ...]:
    if operation is CapabilityName.LOAD_CHANGES:
        return scope.resources
    if operation is CapabilityName.UPDATE_DATABASE:
        return (_CONFIGURATION_RESOURCE,)
    return ()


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


def _read_tail_text(path: Path, max_bytes: int) -> str:
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - max_bytes))
        data = handle.read(max_bytes)
    return data.decode("utf-8", errors="replace")


def _process_diagnostics(
    outcome: ProcessOutcome,
    log_path: Path,
) -> tuple[Diagnostic, ...]:
    diagnostics: list[Diagnostic] = []
    if outcome.stdout:
        diagnostics.append(
            Diagnostic.bounded("onec.extension.stdout", "owned 1C stdout", outcome.stdout)
        )
    if outcome.stderr:
        diagnostics.append(
            Diagnostic.bounded("onec.extension.stderr", "owned 1C stderr", outcome.stderr)
        )
    try:
        tail = _read_tail_text(log_path, MAX_DIAGNOSTIC_RAW_CHARS) if log_path.is_file() else ""
    except OSError as exc:
        diagnostics.append(
            Diagnostic.bounded(
                "onec.extension.out_read_failed",
                "failed to read 1C extension /Out log",
                str(exc),
            )
        )
    else:
        if tail:
            diagnostics.append(
                Diagnostic.bounded("onec.extension.out", "1C extension /Out tail", tail)
            )
    if outcome.exit_code not in {0, None}:
        diagnostics.append(
            Diagnostic.bounded(
                "onec.extension.process_exit_nonzero",
                f"1C extension process exited with code {outcome.exit_code}",
            )
        )
    if not outcome.termination_confirmed:
        diagnostics.append(
            Diagnostic.bounded(
                "onec.extension.termination_unconfirmed",
                "owned 1C extension process termination could not be confirmed",
            )
        )
    return tuple(diagnostics)


def _unknown(
    operation: CapabilityName,
    scope: OperationScope,
    message: str,
    started_at: float,
    evidence: tuple[EvidenceRef, ...],
    *,
    diagnostics: tuple[Diagnostic, ...] = (),
) -> OperationResult[None]:
    return OperationResult(
        operation,
        OperationStatus.UNKNOWN,
        max(0.0, perf_counter() - started_at),
        scope,
        affected_resources=_mutation_resources(operation, scope),
        evidence=evidence,
        diagnostics=diagnostics,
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
    diagnostics: tuple[Diagnostic, ...] = (),
) -> OperationResult[None]:
    duration = started_at if started_at == 0.0 else max(0.0, perf_counter() - started_at)
    return OperationResult(
        operation,
        status,
        duration,
        scope,
        evidence=evidence,
        diagnostics=diagnostics,
        failure=OperationFailure(kind, message, retryability, mutation_state),
    )


__all__ = ["OneCExtensionAdapter", "OneCExtensionSettings"]
