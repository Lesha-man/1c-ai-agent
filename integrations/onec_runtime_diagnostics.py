from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from tools.backends import ToolBackendIdentity
from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityManifest,
    CapabilityName,
    Diagnostic,
    EvidenceKind,
    EvidenceRef,
    FailureKind,
    MutationState,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    Retryability,
)
from tools.runtime_diagnostics import (
    EventLogLevel,
    EventLogRecord,
    EventLogRequest,
    EventLogResult,
    EventLogTransactionStatus,
    QueryCell,
    QueryColumn,
    QueryRow,
    QueryValueKind,
    ReadOnlyQueryRequest,
    ReadOnlyQueryResult,
    repository_runtime_diagnostics_identity,
    runtime_diagnostic_capabilities,
)

from .onec_cli.process import (
    AsyncOwnedProcessRunner,
    ProcessOutcome,
    ProcessRequest,
    ProcessRunner,
    ProcessStartupError,
)

_JSON_WORST_CASE_BYTES_PER_CHAR = 6
_RESULT_BASE_OVERHEAD_BYTES = 64 * 1024
_QUERY_CELL_JSON_OVERHEAD_BYTES = 256
_QUERY_COLUMN_MAX_CHARS = 256
_EVENT_RECORD_JSON_OVERHEAD_BYTES = 4096
_SCRIPT = Path(__file__).with_name("onec_runtime_diagnostics.ps1")
_DISPOSABLE_TEST_MARKER = ".onec-ai-disposable-test"
_DISPOSABLE_TEST_MARKER_VALUE = "onec-ai-disposable-test-v1"
_WINDOWS_REPARSE_POINT = 0x400


@dataclass(frozen=True, slots=True)
class OneCRuntimeDiagnosticsSettings:
    infobase_path: Path
    evidence_root: Path
    platform_revision: str
    disposable_test_infobase: bool
    platform_bin: Path
    powershell_executable: Path | None = None

    def __post_init__(self) -> None:
        infobase = Path(os.path.abspath(self.infobase_path))
        evidence = Path(os.path.abspath(self.evidence_root))
        if not isinstance(self.platform_revision, str) or not self.platform_revision.strip():
            raise ValueError("runtime diagnostics platform_revision must be non-empty")
        if not isinstance(self.disposable_test_infobase, bool):
            raise TypeError("disposable_test_infobase must be boolean")
        platform_bin = Path(os.path.abspath(self.platform_bin))
        run_root = infobase.parent
        if run_root == Path(run_root.anchor):
            raise ValueError("runtime diagnostics disposable run root cannot be a filesystem root")
        if evidence == run_root or run_root in evidence.parents:
            raise ValueError("runtime diagnostics evidence must be outside the disposable run root")
        powershell = (
            Path(os.path.abspath(self.powershell_executable))
            if self.powershell_executable is not None
            else None
        )
        object.__setattr__(self, "infobase_path", infobase)
        object.__setattr__(self, "evidence_root", evidence)
        object.__setattr__(self, "platform_revision", self.platform_revision.strip())
        object.__setattr__(self, "platform_bin", platform_bin)
        object.__setattr__(self, "powershell_executable", powershell)


class PowerShellComRuntimeDiagnostics:
    """Bounded official COM diagnostics for one task-owned disposable file TEST."""

    def __init__(
        self,
        settings: OneCRuntimeDiagnosticsSettings,
        *,
        runner: ProcessRunner | None = None,
        environ: dict[str, str] | None = None,
        com_registration_resolver: Callable[[], tuple[Path, ...]] | None = None,
    ) -> None:
        self._settings = settings
        self._runner = runner or AsyncOwnedProcessRunner(capture_limit_chars=8192)
        self._com_registration_resolver = (
            com_registration_resolver or _registered_com_connector_paths
        )
        env = os.environ if environ is None else environ
        configured = settings.powershell_executable
        if configured is not None:
            self._powershell = configured if configured.is_file() else None
        else:
            found = shutil.which("powershell.exe", path=env.get("PATH"))
            self._powershell = None if found is None else Path(found)
        self._backend_identity = repository_runtime_diagnostics_identity(settings.platform_revision)

    @property
    def backend_identity(self) -> ToolBackendIdentity:
        return self._backend_identity

    def capabilities(self) -> CapabilityManifest:
        if not self._settings.disposable_test_infobase:
            return _unavailable_manifest(
                "runtime diagnostics are restricted to an explicitly disposable TEST infobase"
            )
        if self._powershell is None:
            return _unavailable_manifest("Windows PowerShell is unavailable")
        if not _SCRIPT.is_file():
            return _unavailable_manifest("repository runtime diagnostics bridge is unavailable")
        registration_problem = _com_registration_problem(
            self._settings,
            self._com_registration_resolver,
        )
        if registration_problem is not None:
            return _unavailable_manifest(registration_problem)
        return runtime_diagnostic_capabilities()

    async def read_only_query(
        self,
        request: ReadOnlyQueryRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[ReadOnlyQueryResult]:
        if not isinstance(request, ReadOnlyQueryRequest):
            return self._invalid(
                request_operation="read_only_query",
                message="read-only query request has invalid type",
            )
        payload = {
            "schema_version": 1,
            "kind": "query",
            "text": request.text,
            "parameters": [{"name": item.name, "value": item.value} for item in request.parameters],
            "limits": {
                "max_rows": request.limits.max_rows,
                "max_columns": request.limits.max_columns,
                "max_cell_chars": request.limits.max_cell_chars,
                "max_result_text_chars": request.limits.max_result_text_chars,
            },
        }
        result = await self._execute("read_only_query", payload, controls)
        if not result.succeeded:
            return cast(OperationResult[ReadOnlyQueryResult], result)
        assert isinstance(result.value, dict)
        try:
            value = self._query_value(result.value, request)
        except (TypeError, ValueError, KeyError) as exc:
            return self._malformed_success("read_only_query", result, exc)
        return OperationResult(
            result.operation,
            OperationStatus.SUCCEEDED,
            result.duration_seconds,
            OperationScope.full(),
            value=value,
            evidence=result.evidence,
            diagnostics=result.diagnostics,
        )

    async def read_event_log(
        self,
        request: EventLogRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[EventLogResult]:
        if not isinstance(request, EventLogRequest):
            return self._invalid(
                request_operation="read_event_log",
                message="event-log request has invalid type",
            )
        filter_ = request.filter
        payload = {
            "schema_version": 1,
            "kind": "event_log",
            "filter": {
                "start": filter_.start.isoformat(),
                "end": None if filter_.end is None else filter_.end.isoformat(),
                "levels": [item.value for item in filter_.levels],
                "transaction_statuses": [item.value for item in filter_.transaction_statuses],
                "event_names": list(filter_.event_names),
                "application_names": list(filter_.application_names),
                "session": filter_.session,
                "metadata_names": list(filter_.metadata_names),
                "data_references": list(filter_.data_references),
            },
            "limits": {
                "max_records": request.limits.max_records,
                "max_text_chars": request.limits.max_text_chars,
                "max_total_text_chars": request.limits.max_total_text_chars,
            },
        }
        result = await self._execute("read_event_log", payload, controls)
        if not result.succeeded:
            return cast(OperationResult[EventLogResult], result)
        assert isinstance(result.value, dict)
        try:
            value = self._event_log_value(result.value, request)
        except (TypeError, ValueError, KeyError) as exc:
            return self._malformed_success("read_event_log", result, exc)
        return OperationResult(
            result.operation,
            OperationStatus.SUCCEEDED,
            result.duration_seconds,
            OperationScope.full(),
            value=value,
            evidence=result.evidence,
            diagnostics=result.diagnostics,
        )

    async def _execute(
        self,
        operation_name: str,
        payload: dict[str, object],
        controls: OperationControls,
    ) -> OperationResult[dict[str, Any]]:
        operation = (
            CapabilityName.READ_ONLY_QUERY
            if operation_name == "read_only_query"
            else CapabilityName.READ_EVENT_LOG
        )
        manifest = self.capabilities()
        capability = manifest.get(operation)
        if capability is None or not capability.available:
            return OperationResult(
                operation,
                OperationStatus.UNAVAILABLE,
                0.0,
                OperationScope.full(),
                failure=OperationFailure(
                    FailureKind.CAPABILITY_UNAVAILABLE,
                    (capability.unavailable_reason if capability else None)
                    or "runtime diagnostics capability is unavailable",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        attestation_problem = _disposable_test_attestation_problem(self._settings)
        if attestation_problem is not None:
            return _failure(
                operation,
                0.0,
                FailureKind.SOURCE_VALIDATION,
                attestation_problem,
                Retryability.NEVER,
            )
        assert self._powershell is not None
        run_dir = self._settings.evidence_root / f"{operation.value}-{uuid4().hex}"
        request_path = run_dir / "request.json"
        result_path = run_dir / "result.json"
        try:
            run_dir.mkdir(parents=True, exist_ok=False)
            request_path.write_text(
                json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                encoding="utf-8",
            )
        except OSError:
            try:
                run_dir.rmdir()
            except OSError:
                pass
            return _failure(
                operation,
                0.0,
                FailureKind.TOOL_STARTUP,
                "runtime diagnostics evidence path could not be prepared",
                Retryability.SAFE,
            )
        request = ProcessRequest(
            executable=self._powershell,
            arguments=(
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(_SCRIPT),
                "-InfobasePath",
                str(self._settings.infobase_path),
                "-ExpectedComDll",
                str(self._settings.platform_bin / "comcntr.dll"),
                "-RequestPath",
                str(request_path),
                "-ResultPath",
                str(result_path),
            ),
        )
        try:
            try:
                outcome = await self._runner.run(request, controls)
            except ProcessStartupError as exc:
                return _failure(
                    operation,
                    0.0,
                    FailureKind.TOOL_STARTUP,
                    str(exc),
                    Retryability.SAFE,
                )
        finally:
            request_path.unlink(missing_ok=True)

        if not outcome.termination_confirmed:
            return _failure(
                operation,
                outcome.duration_seconds,
                FailureKind.INTERNAL,
                "runtime diagnostics process termination could not be confirmed; "
                "retry requires owned-process reconciliation",
                Retryability.AFTER_RECONCILIATION,
            )
        if outcome.cancelled:
            return _failure(
                operation,
                outcome.duration_seconds,
                FailureKind.CANCELLED,
                "runtime diagnostics operation was cancelled",
                Retryability.NEVER,
                status=OperationStatus.CANCELLED,
            )
        if outcome.timed_out:
            return _failure(
                operation,
                outcome.duration_seconds,
                FailureKind.TIMEOUT,
                "runtime diagnostics operation timed out",
                Retryability.SAFE,
            )
        result_limit_bytes = _result_limit_bytes(operation_name, payload)
        try:
            if result_path.stat().st_size > result_limit_bytes:
                return _failure(
                    operation,
                    outcome.duration_seconds,
                    FailureKind.INTERNAL,
                    "runtime diagnostics result exceeded repository bound",
                    Retryability.SAFE,
                )
            raw = result_path.read_bytes()
        except OSError:
            return _failure(
                operation,
                outcome.duration_seconds,
                FailureKind.INTERNAL,
                _missing_result_message(outcome),
                Retryability.SAFE,
            )
        if len(raw) > result_limit_bytes:
            return _failure(
                operation,
                outcome.duration_seconds,
                FailureKind.INTERNAL,
                "runtime diagnostics result exceeded repository bound",
                Retryability.SAFE,
            )
        try:
            decoded = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _failure(
                operation,
                outcome.duration_seconds,
                FailureKind.INTERNAL,
                "runtime diagnostics bridge returned malformed JSON",
                Retryability.SAFE,
            )
        if not isinstance(decoded, dict):
            return _failure(
                operation,
                outcome.duration_seconds,
                FailureKind.INTERNAL,
                "runtime diagnostics bridge returned an invalid result shape",
                Retryability.SAFE,
            )
        if outcome.exit_code != 0 and decoded.get("ok") is True:
            return _failure(
                operation,
                outcome.duration_seconds,
                FailureKind.INTERNAL,
                "runtime diagnostics bridge exited unsuccessfully despite a success payload",
                Retryability.SAFE,
            )
        if decoded.get("ok") is not True:
            kind = _failure_kind(decoded.get("failure_kind"))
            message = decoded.get("message")
            return _failure(
                operation,
                outcome.duration_seconds,
                kind,
                message
                if isinstance(message, str) and message.strip()
                else "runtime diagnostics failed",
                Retryability.NEVER if kind is FailureKind.INVALID_INPUT else Retryability.SAFE,
            )
        evidence = EvidenceRef(
            f"{run_dir.name}:native-result",
            EvidenceKind.NATIVE_RESULT,
            str(result_path),
            sha256=hashlib.sha256(raw).hexdigest(),
            media_type="application/json",
        )
        diagnostics: list[Diagnostic] = []
        if outcome.stdout_truncated or outcome.stderr_truncated:
            diagnostics.append(
                Diagnostic.bounded(
                    "onec.runtime_diagnostics.process_output_truncated",
                    "owned bridge process output was truncated; authoritative JSON result was retained",
                )
            )
        return OperationResult(
            operation,
            OperationStatus.SUCCEEDED,
            outcome.duration_seconds,
            OperationScope.full(),
            value=decoded,
            evidence=(evidence,),
            diagnostics=tuple(diagnostics),
        )

    def _query_value(
        self,
        payload: dict[str, Any],
        request: ReadOnlyQueryRequest,
    ) -> ReadOnlyQueryResult:
        if payload.get("kind") != "query":
            raise ValueError("query result kind mismatch")
        columns_raw = payload.get("columns")
        rows_raw = payload.get("rows")
        if not isinstance(columns_raw, list) or not isinstance(rows_raw, list):
            raise TypeError("query result rows/columns must be arrays")
        if len(columns_raw) > request.limits.max_columns:
            raise ValueError("query result exceeded requested column bound")
        if len(rows_raw) > request.limits.max_rows:
            raise ValueError("query result exceeded requested row bound")
        columns = tuple(QueryColumn(_string(item, "query column")) for item in columns_raw)
        rows: list[QueryRow] = []
        text_chars = 0
        for row_raw in rows_raw:
            if not isinstance(row_raw, list):
                raise TypeError("query row must be an array")
            cells: list[QueryCell] = []
            for cell_raw in row_raw:
                if not isinstance(cell_raw, dict):
                    raise TypeError("query cell must be an object")
                full_sha = cell_raw.get("full_sha256")
                text = _string(cell_raw.get("text"), "query cell text", allow_empty=True)
                if len(text) > request.limits.max_cell_chars:
                    raise ValueError("query cell exceeded requested text bound")
                text_chars += len(text)
                if text_chars > request.limits.max_result_text_chars:
                    raise ValueError("query result exceeded requested total text bound")
                cells.append(
                    QueryCell(
                        QueryValueKind(_string(cell_raw.get("kind"), "query cell kind")),
                        text,
                        _boolean(cell_raw.get("truncated"), "query cell truncated"),
                        None if full_sha is None else _string(full_sha, "query cell fingerprint"),
                    )
                )
            rows.append(QueryRow(tuple(cells)))
        reasons = _reasons(payload.get("truncation_reasons"))
        return ReadOnlyQueryResult(
            self._backend_identity,
            columns,
            tuple(rows),
            _boolean(payload.get("truncated"), "query result truncated"),
            reasons,
        )

    def _event_log_value(
        self,
        payload: dict[str, Any],
        request: EventLogRequest,
    ) -> EventLogResult:
        if payload.get("kind") != "event_log":
            raise ValueError("event-log result kind mismatch")
        records_raw = payload.get("records")
        if not isinstance(records_raw, list):
            raise TypeError("event-log records must be an array")
        if len(records_raw) > request.limits.max_records:
            raise ValueError("event-log result exceeded requested record bound")
        records: list[EventLogRecord] = []
        total_text = 0
        for raw in records_raw:
            if not isinstance(raw, dict):
                raise TypeError("event-log record must be an object")
            level_raw = raw.get("level")
            status_raw = raw.get("transaction_status")
            moment = datetime.fromisoformat(_string(raw.get("moment"), "event-log moment"))
            text_fields = {
                "application_name": _string(
                    raw.get("application_name"), "application", allow_empty=True
                ),
                "user": _string(raw.get("user"), "user", allow_empty=True),
                "session": _string(raw.get("session"), "session", allow_empty=True),
                "metadata": _string(raw.get("metadata"), "metadata", allow_empty=True),
                "comment": _string(raw.get("comment"), "comment", allow_empty=True),
                "data": _string(raw.get("data"), "data", allow_empty=True),
            }
            if any(len(value) > request.limits.max_text_chars for value in text_fields.values()):
                raise ValueError("event-log field exceeded requested text bound")
            total_text += sum(len(value) for value in text_fields.values())
            if total_text > request.limits.max_total_text_chars:
                raise ValueError("event-log result exceeded requested total text bound")
            identity_raw = raw.get("filter_identity")
            if identity_raw is None:
                identity: dict[str, Any] = {}
            elif isinstance(identity_raw, dict):
                identity = identity_raw
            else:
                raise TypeError("event-log filter_identity must be an object")
            record = EventLogRecord(
                moment=moment,
                level=None if level_raw is None else EventLogLevel(_string(level_raw, "level")),
                event_name=_string(raw.get("event_name"), "event name"),
                application_name=text_fields["application_name"],
                user=text_fields["user"],
                session=text_fields["session"],
                transaction_status=(
                    None
                    if status_raw is None
                    else EventLogTransactionStatus(_string(status_raw, "transaction status"))
                ),
                metadata=text_fields["metadata"],
                comment=text_fields["comment"],
                data=text_fields["data"],
                text_truncated=_boolean(
                    raw.get("text_truncated"),
                    "event-log text_truncated",
                ),
            )
            if not _event_record_matches_request(record, request, identity):
                raise ValueError("event-log result did not satisfy the semantic request")
            records.append(record)
        reasons = _reasons(payload.get("truncation_reasons"))
        return EventLogResult(
            self._backend_identity,
            tuple(records),
            _boolean(payload.get("truncated"), "event-log result truncated"),
            reasons,
        )

    def _invalid(
        self,
        *,
        request_operation: str,
        message: str,
    ) -> OperationResult[Any]:
        operation = (
            CapabilityName.READ_ONLY_QUERY
            if request_operation == "read_only_query"
            else CapabilityName.READ_EVENT_LOG
        )
        return _failure(
            operation,
            0.0,
            FailureKind.INVALID_INPUT,
            message,
            Retryability.NEVER,
        )

    def _malformed_success(
        self,
        operation_name: str,
        result: OperationResult[dict[str, Any]],
        exc: Exception,
    ) -> OperationResult[Any]:
        operation = (
            CapabilityName.READ_ONLY_QUERY
            if operation_name == "read_only_query"
            else CapabilityName.READ_EVENT_LOG
        )
        return OperationResult(
            operation,
            OperationStatus.FAILED,
            result.duration_seconds,
            OperationScope.full(),
            evidence=result.evidence,
            diagnostics=result.diagnostics,
            failure=OperationFailure(
                FailureKind.INTERNAL,
                f"runtime diagnostics result normalization failed: {type(exc).__name__}",
                Retryability.SAFE,
                MutationState.NOT_MUTATED,
            ),
        )


def _result_limit_bytes(operation_name: str, payload: dict[str, object]) -> int:
    limits = cast(dict[str, int], payload["limits"])
    if operation_name == "read_only_query":
        max_rows = limits["max_rows"]
        max_columns = limits["max_columns"]
        text_bytes = limits["max_result_text_chars"] * _JSON_WORST_CASE_BYTES_PER_CHAR
        cell_overhead = max_rows * max_columns * _QUERY_CELL_JSON_OVERHEAD_BYTES
        column_overhead = max_columns * (
            (_QUERY_COLUMN_MAX_CHARS * _JSON_WORST_CASE_BYTES_PER_CHAR) + 16
        )
        return _RESULT_BASE_OVERHEAD_BYTES + text_bytes + cell_overhead + column_overhead
    text_bytes = limits["max_total_text_chars"] * _JSON_WORST_CASE_BYTES_PER_CHAR
    record_overhead = limits["max_records"] * _EVENT_RECORD_JSON_OVERHEAD_BYTES
    return _RESULT_BASE_OVERHEAD_BYTES + text_bytes + record_overhead


def _registered_com_connector_paths() -> tuple[Path, ...]:
    if os.name != "nt":
        return ()
    import winreg

    views = [0]
    for name in ("KEY_WOW64_64KEY", "KEY_WOW64_32KEY"):
        value = getattr(winreg, name, 0)
        if value and value not in views:
            views.append(value)
    found: list[Path] = []

    def read_default(subkey: str, access: int) -> str | None:
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, subkey, 0, access) as key:
                value, _ = winreg.QueryValueEx(key, "")
        except OSError:
            return None
        return value if isinstance(value, str) and value.strip() else None

    for view in views:
        access = winreg.KEY_READ | view
        clsid = read_default(r"V83.COMConnector\CLSID", access)
        if clsid is None:
            cur_ver = read_default(r"V83.COMConnector\CurVer", access)
            if cur_ver is not None:
                clsid = read_default(cur_ver + r"\CLSID", access)
        if clsid is None:
            continue
        server = read_default("CLSID\\" + clsid + "\\InprocServer32", access)
        if server is None:
            continue
        path = Path(os.path.expandvars(server.strip().strip('"')))
        if not any(_same_path(path, existing) for existing in found):
            found.append(path)
    return tuple(found)


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def _com_registration_problem(
    settings: OneCRuntimeDiagnosticsSettings,
    resolver: Callable[[], tuple[Path, ...]],
) -> str | None:
    expected = settings.platform_bin / "comcntr.dll"
    if not expected.is_file():
        return "configured 1C COM connector library is unavailable"
    try:
        registered = resolver()
    except OSError:
        registered = ()
    if not any(_same_path(expected, candidate) for candidate in registered):
        return "V83.COMConnector registration does not match the configured 1C platform"
    return None


def _disposable_test_attestation_problem(
    settings: OneCRuntimeDiagnosticsSettings,
) -> str | None:
    run_root = settings.infobase_path.parent
    database = settings.infobase_path / "1Cv8.1CD"
    marker = run_root / _DISPOSABLE_TEST_MARKER
    for label, path, expected_directory in (
        ("disposable run root", run_root, True),
        ("disposable TEST infobase", settings.infobase_path, True),
        ("disposable TEST database", database, False),
        ("disposable run marker", marker, False),
    ):
        if _path_has_link_or_reparse_component(path):
            return f"runtime diagnostics {label} contains a link or reparse point"
        try:
            info = path.lstat()
        except OSError:
            return f"runtime diagnostics {label} is unavailable"
        if expected_directory:
            valid = stat.S_ISDIR(info.st_mode)
        else:
            valid = stat.S_ISREG(info.st_mode)
        if not valid:
            kind = "directory" if expected_directory else "file"
            return f"runtime diagnostics {label} is not a real {kind}"
    if _path_has_link_or_reparse_component(settings.evidence_root):
        return "runtime diagnostics evidence path contains a link or reparse point"
    try:
        marker_value = marker.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return "runtime diagnostics disposable run marker cannot be read"
    if marker_value != _DISPOSABLE_TEST_MARKER_VALUE:
        return "runtime diagnostics infobase is not marked as a task-owned disposable TEST"
    return None


def _path_has_link_or_reparse_component(path: Path) -> bool:
    absolute = Path(os.path.abspath(path))
    current = Path(absolute.anchor)
    parts = absolute.parts[1:] if absolute.anchor else absolute.parts
    for part in parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & _WINDOWS_REPARSE_POINT
        ):
            return True
    return False


def _event_record_matches_request(
    record: EventLogRecord,
    request: EventLogRequest,
    identity: dict[str, Any],
) -> bool:
    filter_ = request.filter
    if record.moment < filter_.start or (filter_.end is not None and record.moment > filter_.end):
        return False
    if filter_.levels and record.level not in filter_.levels:
        return False
    if (
        filter_.transaction_statuses
        and record.transaction_status not in filter_.transaction_statuses
    ):
        return False
    if filter_.event_names and record.event_name.casefold() not in {
        item.casefold() for item in filter_.event_names
    }:
        return False
    if filter_.application_names and not _identity_matches_any(
        identity,
        "application_name_sha256",
        filter_.application_names,
        ignore_case=True,
    ):
        return False
    if filter_.session is not None and not _identity_matches_any(
        identity,
        "session_sha256",
        (filter_.session,),
        ignore_case=False,
    ):
        return False
    if filter_.metadata_names and not _identity_matches_any(
        identity,
        "metadata_sha256",
        filter_.metadata_names,
        ignore_case=True,
    ):
        return False
    return not filter_.data_references or _identity_matches_any(
        identity,
        "data_sha256",
        filter_.data_references,
        ignore_case=True,
    )


def _identity_matches_any(
    identity: dict[str, Any],
    field: str,
    candidates: tuple[str, ...],
    *,
    ignore_case: bool,
) -> bool:
    digest = _string(identity.get(field), field)
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError(f"{field} must be one lowercase SHA-256 digest")
    for candidate in candidates:
        normalized = candidate.lower() if ignore_case else candidate
        if hashlib.sha256(normalized.encode("utf-8")).hexdigest() == digest:
            return True
    return False


def _missing_result_message(outcome: ProcessOutcome) -> str:
    message = (
        f"runtime diagnostics bridge returned no result artifact (exit_code={outcome.exit_code})"
    )
    output = outcome.stderr.strip() or outcome.stdout.strip()
    if output:
        normalized = " ".join(output.split())
        message += f": {normalized[:1024]}"
    return message


def _unavailable_manifest(reason: str) -> CapabilityManifest:
    from tools.onec import Capability, MutationEffect

    return CapabilityManifest(
        tuple(
            Capability(
                name,
                False,
                MutationEffect.READ_ONLY,
                False,
                False,
                True,
                unavailable_reason=reason,
            )
            for name in (CapabilityName.READ_ONLY_QUERY, CapabilityName.READ_EVENT_LOG)
        )
    )


def _failure(
    operation: CapabilityName,
    duration: float,
    kind: FailureKind,
    message: str,
    retryability: Retryability,
    *,
    status: OperationStatus = OperationStatus.FAILED,
) -> OperationResult[Any]:
    return OperationResult(
        operation,
        status,
        duration,
        OperationScope.full(),
        failure=OperationFailure(
            kind,
            message[:4096] or kind.value,
            retryability,
            MutationState.NOT_MUTATED,
        ),
    )


def _failure_kind(value: object) -> FailureKind:
    if value == "invalid_input":
        return FailureKind.INVALID_INPUT
    if value == "platform_startup":
        return FailureKind.PLATFORM_STARTUP
    return FailureKind.INTERNAL


def _boolean(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{field} must be a boolean")
    return value


def _string(value: object, field: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        raise TypeError(f"{field} must be a string")
    return value


def _reasons(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise TypeError("truncation reasons must be a string array")
    return tuple(value)


__all__ = [
    "OneCRuntimeDiagnosticsSettings",
    "PowerShellComRuntimeDiagnostics",
]
