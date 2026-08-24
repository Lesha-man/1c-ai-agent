from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from time import perf_counter
from typing import Any
from uuid import uuid4

from tools.onec import (
    DEFAULT_CONTROLS,
    MAX_DIAGNOSTIC_RAW_CHARS,
    MAX_FAILURE_MESSAGE_CHARS,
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
    SearchMatch,
    SourcePath,
    TestObservation,
    TestScenarioId,
    TextSnapshot,
)

from .check_profile import ConfigurationCheckProfile
from .process import (
    AsyncOwnedProcessRunner,
    ProcessOutcome,
    ProcessRequest,
    ProcessRunner,
    ProcessStartupError,
)

_RESULT_FILE_LIMIT_BYTES = 512
_RESULT_POLL_SECONDS = 0.05
_CONFIGURATION_RESOURCE = ResourceRef(ResourceKind.CONFIGURATION, "infobase-configuration")


@dataclass(frozen=True, slots=True)
class OneCCliSettings:
    infobase_path: Path
    evidence_root: Path
    executable: Path | None = None
    disposable_test_infobase: bool = False
    result_settle_seconds: float = 1.0
    configuration_check_profile: ConfigurationCheckProfile = ConfigurationCheckProfile.STRICT

    def __post_init__(self) -> None:
        infobase = Path(os.path.abspath(self.infobase_path))
        evidence = Path(os.path.abspath(self.evidence_root))
        executable = Path(os.path.abspath(self.executable)) if self.executable is not None else None
        if evidence == infobase or infobase in evidence.parents:
            raise ValueError("1C evidence_root must be outside the target infobase")
        if not 0 < self.result_settle_seconds <= 10:
            raise ValueError("result_settle_seconds must be between 0 and 10")
        if not isinstance(self.configuration_check_profile, ConfigurationCheckProfile):
            raise ValueError("configuration_check_profile must be a ConfigurationCheckProfile")
        object.__setattr__(self, "infobase_path", infobase)
        object.__setattr__(self, "evidence_root", evidence)
        object.__setattr__(self, "executable", executable)


def resolve_onec_executable(
    explicit: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[Path | None, str | None]:
    env = os.environ if environ is None else environ
    candidate: Path | None = explicit
    source = "explicit configuration"
    if candidate is None:
        onec_exe = env.get("ONEC_EXE", "").strip()
        onec_bin = env.get("ONEC_BIN", "").strip()
        if onec_exe:
            candidate = Path(onec_exe)
            source = "ONEC_EXE"
        elif onec_bin:
            candidate = Path(onec_bin) / "1cv8.exe"
            source = "ONEC_BIN"
        else:
            return None, "set ONEC_EXE or ONEC_BIN to the installed 1C platform"

    resolved = Path(os.path.abspath(candidate))
    if not resolved.is_file():
        return None, f"1C executable from {source} was not found: {resolved}"
    return resolved, None


class _NativeResultState(str, Enum):
    OK = "ok"
    MISSING = "missing"
    MALFORMED = "malformed"
    CANCELLED = "cancelled"
    WAIT_TIMEOUT = "wait_timeout"


@dataclass(frozen=True, slots=True)
class _NativeResult:
    state: _NativeResultState
    value: int | None = None
    raw: str = ""


class OneCCliAdapter:
    """Narrow official Designer adapter for authoritative check/update operations."""

    def __init__(
        self,
        settings: OneCCliSettings,
        *,
        runner: ProcessRunner | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._settings = settings
        self._runner = runner or AsyncOwnedProcessRunner()
        self._executable, self._platform_unavailable_reason = resolve_onec_executable(
            settings.executable,
            environ=environ,
        )

    def capabilities(self) -> CapabilityManifest:
        platform_reason = self._platform_unavailable_reason
        check_available = self._executable is not None
        update_available = check_available and self._settings.disposable_test_infobase
        update_reason = platform_reason
        if check_available and not self._settings.disposable_test_infobase:
            update_reason = (
                "database update is restricted to an explicitly disposable TEST infobase"
            )

        unsupported = "official CLI adapter intentionally does not own this capability"
        check_semantics = " ".join(
            ("Designer /CheckConfig", *self._settings.configuration_check_profile.arguments)
        )
        return CapabilityManifest(
            (
                Capability(
                    name=CapabilityName.SEARCH_CODE,
                    available=False,
                    mutation_effect=MutationEffect.READ_ONLY,
                    supports_partial=False,
                    requires_baseline=False,
                    supports_cancellation=False,
                    unavailable_reason=unsupported,
                ),
                Capability(
                    name=CapabilityName.READ_TEXT,
                    available=False,
                    mutation_effect=MutationEffect.READ_ONLY,
                    supports_partial=False,
                    requires_baseline=False,
                    supports_cancellation=False,
                    unavailable_reason=unsupported,
                ),
                Capability(
                    name=CapabilityName.WRITE_TEXT,
                    available=False,
                    mutation_effect=MutationEffect.WORKSPACE,
                    supports_partial=False,
                    requires_baseline=True,
                    supports_cancellation=False,
                    unavailable_reason=unsupported,
                ),
                Capability(
                    name=CapabilityName.DUMP_OBJECTS,
                    available=False,
                    mutation_effect=MutationEffect.WORKSPACE,
                    supports_partial=True,
                    requires_baseline=True,
                    supports_cancellation=False,
                    unavailable_reason="partial dump/load is owned by the dedicated integration path",
                ),
                Capability(
                    name=CapabilityName.LOAD_CHANGES,
                    available=False,
                    mutation_effect=MutationEffect.INFOBASE,
                    supports_partial=True,
                    requires_baseline=True,
                    supports_cancellation=False,
                    unavailable_reason="partial dump/load is owned by the dedicated integration path",
                ),
                Capability(
                    name=CapabilityName.CHECK_CONFIGURATION,
                    available=check_available,
                    mutation_effect=MutationEffect.READ_ONLY,
                    supports_partial=False,
                    requires_baseline=False,
                    supports_cancellation=True,
                    limitations=(check_semantics,),
                    unavailable_reason=None if check_available else platform_reason,
                ),
                Capability(
                    name=CapabilityName.UPDATE_DATABASE,
                    available=update_available,
                    mutation_effect=MutationEffect.INFOBASE,
                    supports_partial=False,
                    requires_baseline=True,
                    supports_cancellation=True,
                    limitations=("explicit /UpdateDBCfg on a disposable TEST file infobase only",),
                    unavailable_reason=None if update_available else update_reason,
                ),
                Capability(
                    name=CapabilityName.RUN_TEST,
                    available=False,
                    mutation_effect=MutationEffect.INFOBASE,
                    supports_partial=False,
                    requires_baseline=True,
                    supports_cancellation=False,
                    unavailable_reason=unsupported,
                ),
            )
        )

    async def search_code(
        self,
        query: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del query, controls
        return self._unavailable(CapabilityName.SEARCH_CODE)

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TextSnapshot]:
        del path, controls
        return self._unavailable(CapabilityName.READ_TEXT)

    async def write_text(
        self,
        path: SourcePath,
        content: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        del path, content, controls
        return self._unavailable(CapabilityName.WRITE_TEXT)

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        del targets, scope, controls
        return self._unavailable(CapabilityName.DUMP_OBJECTS)

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        del paths, scope, controls
        return self._unavailable(CapabilityName.LOAD_CHANGES)

    async def check_configuration(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        return await self._execute_designer(CapabilityName.CHECK_CONFIGURATION, controls)

    async def update_database(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        return await self._execute_designer(CapabilityName.UPDATE_DATABASE, controls)

    async def run_test(
        self,
        scenario: TestScenarioId,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TestObservation]:
        del scenario, controls
        return self._unavailable(CapabilityName.RUN_TEST)

    async def _execute_designer(
        self,
        operation: CapabilityName,
        controls: OperationControls,
    ) -> OperationResult[None]:
        operation_started = perf_counter()
        capability = self.capabilities().get(operation)
        if capability is None or not capability.available:
            return self._unavailable(operation)
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return self._cancelled(operation, 0.0, "operation cancelled before 1C process start")
        if _remaining_seconds(controls, operation_started) <= 0:
            return self._prestart_timeout(operation, 0.0)
        if (
            not self._settings.infobase_path.is_dir()
            or not (self._settings.infobase_path / "1Cv8.1CD").is_file()
        ):
            return self._failed(
                operation,
                FailureKind.INVALID_INPUT,
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
                "target must be an existing file infobase containing 1Cv8.1CD",
                duration_seconds=max(0.0, perf_counter() - operation_started),
            )
        if self._executable is None:
            return self._unavailable(operation)

        try:
            run_dir = self._create_run_dir(operation)
        except OSError as exc:
            return self._failed(
                operation,
                FailureKind.TOOL_STARTUP,
                Retryability.SAFE,
                MutationState.NOT_MUTATED,
                f"could not create 1C evidence directory: {exc}",
                duration_seconds=max(0.0, perf_counter() - operation_started),
            )

        log_path = run_dir / "onec.log"
        result_path = run_dir / "onec.result"
        request = ProcessRequest(
            executable=self._executable,
            arguments=self._build_arguments(operation, log_path, result_path),
        )
        try:
            outcome = await self._runner.run(request, controls)
        except ProcessStartupError as exc:
            detail = str(exc)
            return self._failed(
                operation,
                FailureKind.PLATFORM_STARTUP,
                Retryability.SAFE,
                MutationState.NOT_MUTATED,
                f"1C platform process could not start: {detail}",
                duration_seconds=max(0.0, perf_counter() - operation_started),
                diagnostics=(
                    Diagnostic.bounded(
                        "onec.platform_startup",
                        "1C platform process could not start",
                        detail,
                    ),
                ),
            )

        diagnostics: list[Diagnostic] = []
        try:
            diagnostics.extend(await self._process_diagnostics(outcome, log_path))
            if outcome.cancelled:
                evidence = await self._collect_evidence(run_dir, result_path, log_path)
                duration = max(0.0, perf_counter() - operation_started)
                if operation is CapabilityName.UPDATE_DATABASE and outcome.started:
                    diagnostics.append(
                        Diagnostic.bounded(
                            "onec.cancelled_unknown_state",
                            "UpdateDBCfg was cancelled after process start; reconcile the TEST infobase",
                        )
                    )
                    return self._unknown_update(
                        duration,
                        evidence,
                        tuple(diagnostics),
                        "UpdateDBCfg cancelled",
                    )
                return self._cancelled(
                    operation,
                    duration,
                    "operation cancelled",
                    evidence=evidence,
                    diagnostics=tuple(diagnostics),
                )
            if outcome.timed_out:
                evidence = await self._collect_evidence(run_dir, result_path, log_path)
                duration = max(0.0, perf_counter() - operation_started)
                if operation is CapabilityName.UPDATE_DATABASE and outcome.started:
                    diagnostics.append(
                        Diagnostic.bounded(
                            "onec.timeout_unknown_state",
                            "UpdateDBCfg timed out after process start; reconcile the TEST infobase",
                        )
                    )
                    return self._unknown_update(
                        duration,
                        evidence,
                        tuple(diagnostics),
                        "UpdateDBCfg timed out",
                    )
                return self._failed(
                    operation,
                    FailureKind.TIMEOUT,
                    Retryability.SAFE,
                    MutationState.NOT_MUTATED,
                    "1C process timed out before a successful authoritative result",
                    duration_seconds=duration,
                    evidence=evidence,
                    diagnostics=tuple(diagnostics),
                )

            native = await self._await_native_result(result_path, controls, operation_started)
            evidence = await self._collect_evidence(run_dir, result_path, log_path)
        except asyncio.CancelledError:
            evidence = await self._collect_evidence_after_task_cancel(
                run_dir,
                result_path,
                log_path,
            )
            duration = max(0.0, perf_counter() - operation_started)
            diagnostics.append(
                Diagnostic.bounded(
                    "onec.task_cancelled_after_process",
                    "caller task was cancelled after the 1C process started; retained evidence was collected",
                )
            )
            if operation is CapabilityName.UPDATE_DATABASE and outcome.started:
                return self._unknown_update(
                    duration,
                    evidence,
                    tuple(diagnostics),
                    "UpdateDBCfg task cancelled after process start",
                )
            return self._cancelled(
                operation,
                duration,
                "operation task cancelled after 1C process start",
                evidence=evidence,
                diagnostics=tuple(diagnostics),
            )

        duration = max(0.0, perf_counter() - operation_started)
        diagnostics.extend(self._native_diagnostics(native, outcome))

        if native.state is _NativeResultState.CANCELLED:
            if operation is CapabilityName.UPDATE_DATABASE:
                return self._unknown_update(
                    duration,
                    evidence,
                    tuple(diagnostics),
                    "cancelled while awaiting authoritative UpdateDBCfg result",
                )
            return self._cancelled(
                operation,
                duration,
                "cancelled while awaiting authoritative 1C result",
                evidence=evidence,
                diagnostics=tuple(diagnostics),
            )
        if native.state is _NativeResultState.WAIT_TIMEOUT:
            if operation is CapabilityName.UPDATE_DATABASE:
                return self._unknown_update(
                    duration,
                    evidence,
                    tuple(diagnostics),
                    "UpdateDBCfg result did not settle before the operation deadline",
                )
            return self._failed(
                operation,
                FailureKind.TIMEOUT,
                Retryability.SAFE,
                MutationState.NOT_MUTATED,
                "authoritative 1C result did not settle before the operation deadline",
                duration_seconds=duration,
                evidence=evidence,
                diagnostics=tuple(diagnostics),
            )

        success = (
            outcome.exit_code == 0 and native.state is _NativeResultState.OK and native.value == 0
        )
        if success:
            success_diagnostics = tuple(diagnostics)
            if operation is CapabilityName.UPDATE_DATABASE:
                success_diagnostics += (
                    Diagnostic.bounded(
                        "onec.update_database.completed",
                        "required_decision=caller; performed=true; succeeded=true",
                    ),
                )
            return OperationResult(
                operation=operation,
                status=OperationStatus.SUCCEEDED,
                duration_seconds=duration,
                scope=OperationScope.full(),
                affected_resources=(
                    (_CONFIGURATION_RESOURCE,)
                    if operation is CapabilityName.UPDATE_DATABASE
                    else ()
                ),
                evidence=evidence,
                diagnostics=success_diagnostics,
            )

        if operation is CapabilityName.UPDATE_DATABASE:
            return self._unknown_update(
                duration,
                evidence,
                tuple(diagnostics),
                "UpdateDBCfg did not produce an unambiguous successful native result",
            )
        return self._failed(
            operation,
            FailureKind.CONFIGURATION_CHECK,
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
            "Designer configuration check failed or lacked a valid native result",
            duration_seconds=duration,
            evidence=evidence,
            diagnostics=tuple(diagnostics),
        )

    def _create_run_dir(self, operation: CapabilityName) -> Path:
        self._settings.evidence_root.mkdir(parents=True, exist_ok=True)
        run_dir = self._settings.evidence_root / f"{operation.value}-{uuid4().hex}"
        run_dir.mkdir()
        return run_dir

    def _build_arguments(
        self,
        operation: CapabilityName,
        log_path: Path,
        result_path: Path,
    ) -> tuple[str, ...]:
        semantic: tuple[str, ...]
        if operation is CapabilityName.CHECK_CONFIGURATION:
            semantic = (
                "/CheckConfig",
                *self._settings.configuration_check_profile.arguments,
            )
        elif operation is CapabilityName.UPDATE_DATABASE:
            semantic = ("/UpdateDBCfg",)
        else:
            raise ValueError(f"unsupported official 1C operation: {operation.value}")
        return (
            "DESIGNER",
            "/F",
            str(self._settings.infobase_path),
            *semantic,
            "/Out",
            str(log_path),
            "/DumpResult",
            str(result_path),
            "/DisableStartupDialogs",
        )

    async def _await_native_result(
        self,
        result_path: Path,
        controls: OperationControls,
        operation_started: float,
    ) -> _NativeResult:
        settle_deadline = perf_counter() + self._settings.result_settle_seconds
        while True:
            if controls.cancellation is not None and controls.cancellation.is_cancelled:
                return _NativeResult(_NativeResultState.CANCELLED)
            if result_path.is_file():
                return await asyncio.to_thread(_parse_native_result, result_path)
            remaining = _remaining_seconds(controls, operation_started)
            if remaining <= 0:
                return _NativeResult(_NativeResultState.WAIT_TIMEOUT)
            settle_remaining = settle_deadline - perf_counter()
            if settle_remaining <= 0:
                return _NativeResult(_NativeResultState.MISSING)
            await asyncio.sleep(min(_RESULT_POLL_SECONDS, remaining, settle_remaining))

    async def _collect_evidence(
        self,
        run_dir: Path,
        result_path: Path,
        log_path: Path,
    ) -> tuple[EvidenceRef, ...]:
        evidence: list[EvidenceRef] = []
        if result_path.is_file():
            evidence.append(
                EvidenceRef(
                    evidence_id=f"{run_dir.name}:native-result",
                    kind=EvidenceKind.NATIVE_RESULT,
                    location=str(result_path),
                    sha256=await asyncio.to_thread(_sha256_file, result_path),
                    media_type="text/plain",
                )
            )
        if log_path.is_file():
            evidence.append(
                EvidenceRef(
                    evidence_id=f"{run_dir.name}:log",
                    kind=EvidenceKind.LOG,
                    location=str(log_path),
                    sha256=await asyncio.to_thread(_sha256_file, log_path),
                    media_type="text/plain",
                )
            )
        return tuple(evidence)

    async def _collect_evidence_after_task_cancel(
        self,
        run_dir: Path,
        result_path: Path,
        log_path: Path,
    ) -> tuple[EvidenceRef, ...]:
        collect = asyncio.create_task(self._collect_evidence(run_dir, result_path, log_path))
        while True:
            try:
                return await asyncio.shield(collect)
            except asyncio.CancelledError:
                if collect.done():
                    return collect.result()

    async def _process_diagnostics(
        self,
        outcome: ProcessOutcome,
        log_path: Path,
    ) -> tuple[Diagnostic, ...]:
        diagnostics: list[Diagnostic] = []
        if outcome.stdout:
            diagnostics.append(
                Diagnostic.bounded("onec.process.stdout", "owned 1C stdout", outcome.stdout)
            )
        if outcome.stderr:
            diagnostics.append(
                Diagnostic.bounded("onec.process.stderr", "owned 1C stderr", outcome.stderr)
            )
        if log_path.is_file():
            tail = await asyncio.to_thread(_read_tail_text, log_path, MAX_DIAGNOSTIC_RAW_CHARS)
            if tail:
                diagnostics.append(Diagnostic.bounded("onec.out", "1C /Out tail", tail))
        if not outcome.termination_confirmed:
            diagnostics.append(
                Diagnostic.bounded(
                    "onec.termination_unconfirmed",
                    "owned 1C process termination could not be confirmed within the grace period",
                )
            )
        return tuple(diagnostics)

    @staticmethod
    def _native_diagnostics(
        native: _NativeResult,
        outcome: ProcessOutcome,
    ) -> tuple[Diagnostic, ...]:
        diagnostics: list[Diagnostic] = []
        if outcome.exit_code not in {0, None}:
            diagnostics.append(
                Diagnostic.bounded(
                    "onec.process_exit_nonzero",
                    f"1C process exited with code {outcome.exit_code}",
                )
            )
        if native.state is _NativeResultState.MISSING:
            diagnostics.append(
                Diagnostic.bounded("onec.dump_result_missing", "1C did not create /DumpResult")
            )
        elif native.state is _NativeResultState.MALFORMED:
            diagnostics.append(
                Diagnostic.bounded(
                    "onec.dump_result_malformed",
                    "1C /DumpResult is malformed",
                    native.raw,
                )
            )
        elif native.state is _NativeResultState.OK and native.value != 0:
            diagnostics.append(
                Diagnostic.bounded(
                    "onec.native_result_nonzero",
                    f"1C /DumpResult returned {native.value}",
                    native.raw,
                )
            )
        return tuple(diagnostics)

    def _unavailable(self, operation: CapabilityName) -> OperationResult[Any]:
        capability = self.capabilities().get(operation)
        reason = (
            capability.unavailable_reason
            if capability is not None and capability.unavailable_reason is not None
            else "capability is unavailable"
        )
        return OperationResult(
            operation=operation,
            status=OperationStatus.UNAVAILABLE,
            duration_seconds=0.0,
            scope=OperationScope.full(),
            failure=OperationFailure(
                FailureKind.CAPABILITY_UNAVAILABLE,
                _bounded_failure_message(reason),
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
            ),
        )

    @staticmethod
    def _cancelled(
        operation: CapabilityName,
        duration_seconds: float,
        message: str,
        *,
        evidence: tuple[EvidenceRef, ...] = (),
        diagnostics: tuple[Diagnostic, ...] = (),
    ) -> OperationResult[Any]:
        return OperationResult(
            operation=operation,
            status=OperationStatus.CANCELLED,
            duration_seconds=duration_seconds,
            scope=OperationScope.full(),
            evidence=evidence,
            diagnostics=diagnostics,
            failure=OperationFailure(
                FailureKind.CANCELLED,
                _bounded_failure_message(message),
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
            ),
        )

    @staticmethod
    def _prestart_timeout(
        operation: CapabilityName, duration_seconds: float
    ) -> OperationResult[Any]:
        return OneCCliAdapter._failed(
            operation,
            FailureKind.TIMEOUT,
            Retryability.SAFE,
            MutationState.NOT_MUTATED,
            "operation deadline elapsed before 1C process start",
            duration_seconds=duration_seconds,
        )

    @staticmethod
    def _unknown_update(
        duration_seconds: float,
        evidence: tuple[EvidenceRef, ...],
        diagnostics: tuple[Diagnostic, ...],
        message: str,
    ) -> OperationResult[None]:
        return OperationResult(
            operation=CapabilityName.UPDATE_DATABASE,
            status=OperationStatus.UNKNOWN,
            duration_seconds=duration_seconds,
            scope=OperationScope.full(),
            affected_resources=(_CONFIGURATION_RESOURCE,),
            evidence=evidence,
            diagnostics=diagnostics,
            failure=OperationFailure(
                FailureKind.UNKNOWN_STATE,
                _bounded_failure_message(message),
                Retryability.AFTER_RECONCILIATION,
                MutationState.UNKNOWN,
            ),
        )

    @staticmethod
    def _failed(
        operation: CapabilityName,
        kind: FailureKind,
        retryability: Retryability,
        mutation_state: MutationState,
        message: str,
        *,
        duration_seconds: float,
        evidence: tuple[EvidenceRef, ...] = (),
        diagnostics: tuple[Diagnostic, ...] = (),
    ) -> OperationResult[Any]:
        return OperationResult(
            operation=operation,
            status=OperationStatus.FAILED,
            duration_seconds=duration_seconds,
            scope=OperationScope.full(),
            evidence=evidence,
            diagnostics=diagnostics,
            failure=OperationFailure(
                kind,
                _bounded_failure_message(message),
                retryability,
                mutation_state,
            ),
        )


def _remaining_seconds(controls: OperationControls, operation_started: float) -> float:
    limits: list[float] = []
    if controls.timeout_seconds is not None:
        limits.append(controls.timeout_seconds - (perf_counter() - operation_started))
    if controls.deadline is not None:
        limits.append((controls.deadline - datetime.now(UTC)).total_seconds())
    return min(limits)


def _bounded_failure_message(message: str) -> str:
    if len(message) <= MAX_FAILURE_MESSAGE_CHARS:
        return message
    return message[: MAX_FAILURE_MESSAGE_CHARS - 1] + "…"


def _parse_native_result(path: Path) -> _NativeResult:
    try:
        data = path.read_bytes()
    except OSError as exc:
        return _NativeResult(_NativeResultState.MALFORMED, raw=str(exc))
    if len(data) > _RESULT_FILE_LIMIT_BYTES:
        return _NativeResult(
            _NativeResultState.MALFORMED,
            raw=data[:_RESULT_FILE_LIMIT_BYTES].decode("utf-8", errors="replace"),
        )
    try:
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = data.decode("utf-16").strip()
        else:
            text = data.decode("utf-8-sig").strip()
    except UnicodeError:
        return _NativeResult(
            _NativeResultState.MALFORMED,
            raw=data.decode("utf-8", errors="replace"),
        )
    if not text or not text.lstrip("-").isdigit():
        return _NativeResult(_NativeResultState.MALFORMED, raw=text)
    return _NativeResult(_NativeResultState.OK, value=int(text), raw=text)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _read_tail_text(path: Path, max_bytes: int) -> str:
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - max_bytes))
        data = handle.read(max_bytes)
    return data.decode("utf-8", errors="replace")
