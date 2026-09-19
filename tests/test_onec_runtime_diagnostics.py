from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from integrations.onec_cli.process import ProcessOutcome, ProcessRequest, ProcessRunner
from integrations.onec_runtime_diagnostics import (
    OneCRuntimeDiagnosticsSettings,
    PowerShellComRuntimeDiagnostics,
)
from tools.onec import (
    CapabilityName,
    EvidenceKind,
    FailureKind,
    OperationControls,
    OperationStatus,
    Retryability,
)
from tools.runtime_diagnostics import (
    EventLogFilter,
    EventLogLimits,
    EventLogRequest,
    QueryLimits,
    QueryParameter,
    ReadOnlyQueryRequest,
)


class _Runner(ProcessRunner):
    def __init__(
        self,
        payload: dict[str, object],
        outcome: ProcessOutcome | None = None,
        *,
        write_result: bool = True,
    ) -> None:
        self.payload = payload
        self.outcome = outcome or ProcessOutcome(True, 0, 0.02)
        self.write_result = write_result
        self.requests: list[ProcessRequest] = []
        self.request_payloads: list[dict[str, object]] = []

    async def run(self, request: ProcessRequest, controls: OperationControls) -> ProcessOutcome:
        del controls
        self.requests.append(request)
        args = request.arguments
        request_path = Path(args[args.index("-RequestPath") + 1])
        result_path = Path(args[args.index("-ResultPath") + 1])
        self.request_payloads.append(json.loads(request_path.read_text(encoding="utf-8")))
        if self.write_result:
            result_path.write_text(json.dumps(self.payload), encoding="utf-8")
        return self.outcome


def test_windows_powershell_bridge_is_utf8_bom_encoded() -> None:
    bridge = Path(__file__).parents[1] / "integrations" / "onec_runtime_diagnostics.ps1"
    content = bridge.read_bytes()

    assert content.startswith(b"\xef\xbb\xbf")
    assert content.decode("utf-8-sig").startswith("param(")


def test_windows_powershell_bridge_preserves_com_collections_from_pipeline_enumeration() -> None:
    bridge = Path(__file__).parents[1] / "integrations" / "onec_runtime_diagnostics.ps1"
    content = bridge.read_text(encoding="utf-8-sig")

    assert content.count("return ,$Object.GetType().InvokeMember(") == 2


def _settings(tmp_path: Path) -> OneCRuntimeDiagnosticsSettings:
    run_root = tmp_path / "owned-run"
    infobase = run_root / "infobase"
    infobase.mkdir(parents=True, exist_ok=True)
    (run_root / ".onec-ai-disposable-test").write_text(
        "onec-ai-disposable-test-v1\n",
        encoding="utf-8",
    )
    (infobase / "1Cv8.1CD").write_bytes(b"fixture")
    platform_bin = tmp_path / "onec-bin"
    platform_bin.mkdir()
    (platform_bin / "comcntr.dll").write_bytes(b"fake")
    powershell = tmp_path / "powershell.exe"
    powershell.write_bytes(b"fake")
    return OneCRuntimeDiagnosticsSettings(
        infobase,
        tmp_path / "evidence",
        "8.3.27.1644",
        True,
        platform_bin,
        powershell,
    )


def _adapter(
    settings: OneCRuntimeDiagnosticsSettings,
    *,
    runner: ProcessRunner,
) -> PowerShellComRuntimeDiagnostics:
    expected = settings.platform_bin / "comcntr.dll"
    return PowerShellComRuntimeDiagnostics(
        settings,
        runner=runner,
        com_registration_resolver=lambda: (expected,),
    )


def test_capabilities_fail_closed_when_com_registration_mismatches_platform(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    other = tmp_path / "other-onec" / "comcntr.dll"
    other.parent.mkdir()
    other.write_bytes(b"fake")
    adapter = PowerShellComRuntimeDiagnostics(
        settings,
        runner=_Runner({}),
        com_registration_resolver=lambda: (other,),
    )

    capability = adapter.capabilities().get(CapabilityName.READ_ONLY_QUERY)

    assert capability is not None and not capability.available
    assert capability.unavailable_reason is not None
    assert "registration" in capability.unavailable_reason


@pytest.mark.asyncio
async def test_runtime_diagnostics_rejects_unattested_infobase_before_bridge(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    (settings.infobase_path.parent / ".onec-ai-disposable-test").unlink()
    runner = _Runner({"ok": True, "kind": "query", "columns": ["Probe"], "rows": []})
    adapter = _adapter(settings, runner=runner)

    result = await adapter.read_only_query(ReadOnlyQueryRequest("SELECT 1 AS Probe"))

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.SOURCE_VALIDATION
    assert (
        "task-owned disposable TEST" in result.failure.message or "marker" in result.failure.message
    )
    assert runner.requests == []


@pytest.mark.asyncio
async def test_missing_result_reports_bounded_bridge_process_failure(tmp_path: Path) -> None:
    runner = _Runner(
        {},
        ProcessOutcome(
            True,
            1,
            0.02,
            stderr="ParserError: unexpected token " + ("x" * 2000),
        ),
        write_result=False,
    )
    adapter = _adapter(_settings(tmp_path), runner=runner)

    result = await adapter.read_only_query(ReadOnlyQueryRequest("SELECT 1 AS Probe"))

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.INTERNAL
    assert "exit_code=1" in result.failure.message
    assert "ParserError: unexpected token" in result.failure.message
    assert len(result.failure.message) < 1400


@pytest.mark.asyncio
async def test_query_uses_fixed_bridge_and_returns_bounded_authoritative_result(
    tmp_path: Path,
) -> None:
    full = "x" * 20
    runner = _Runner(
        {
            "ok": True,
            "kind": "query",
            "columns": ["ProbeValue"],
            "rows": [
                [
                    {
                        "kind": "string",
                        "text": "xxxx",
                        "truncated": True,
                        "full_sha256": hashlib.sha256(full.encode()).hexdigest(),
                    }
                ]
            ],
            "truncated": True,
            "truncation_reasons": ["cell_text_limit"],
        }
    )
    adapter = _adapter(_settings(tmp_path), runner=runner)
    result = await adapter.read_only_query(
        ReadOnlyQueryRequest(
            "SELECT &Value AS ProbeValue",
            (QueryParameter("Value", full),),
            QueryLimits(max_rows=2, max_columns=2, max_cell_chars=4, max_result_text_chars=8),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.status is OperationStatus.SUCCEEDED
    assert result.value is not None
    assert result.value.backend.backend_id == "official-com-diagnostics"
    assert result.value.truncated
    assert result.value.rows[0].cells[0].text == "xxxx"
    assert any(item.kind is EvidenceKind.NATIVE_RESULT for item in result.evidence)
    assert runner.requests[0].arguments[0:6] == (
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
    )
    assert "SELECT &Value AS ProbeValue" not in runner.requests[0].arguments
    assert runner.request_payloads[0]["kind"] == "query"
    assert not list((tmp_path / "evidence").rglob("request.json"))


@pytest.mark.asyncio
async def test_event_log_semantics_are_data_not_native_dispatch(tmp_path: Path) -> None:
    runner = _Runner(
        {
            "ok": True,
            "kind": "event_log",
            "records": [
                {
                    "moment": "2026-09-18T10:30:00+00:00",
                    "level": "error",
                    "event_name": "_$Session$_.Start",
                    "application_name": "1CV8C",
                    "user": "",
                    "session": "1",
                    "transaction_status": None,
                    "metadata": "Catalog.Products",
                    "comment": "",
                    "data": "Products.Ref:abc",
                    "text_truncated": False,
                    "filter_identity": {
                        "metadata_sha256": hashlib.sha256(
                            "catalog.products".encode()
                        ).hexdigest(),
                        "data_sha256": hashlib.sha256(
                            "products.ref:abc".encode()
                        ).hexdigest(),
                    },
                }
            ],
            "truncated": False,
            "truncation_reasons": [],
        }
    )
    adapter = _adapter(_settings(tmp_path), runner=runner)
    result = await adapter.read_event_log(
        EventLogRequest(
            EventLogFilter(
                datetime(2026, 9, 18, 10, 0, tzinfo=UTC),
                datetime(2026, 9, 18, 11, 0, tzinfo=UTC),
                event_names=("_$Session$_.Start",),
                metadata_names=("Catalog.Products",),
                data_references=("Products.Ref:abc",),
            ),
            EventLogLimits(max_records=5),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.succeeded
    assert result.value is not None
    assert result.value.records[0].event_name == "_$Session$_.Start"
    payload = runner.request_payloads[0]
    assert payload["kind"] == "event_log"
    filter_payload = payload["filter"]
    assert isinstance(filter_payload, dict)
    assert filter_payload["metadata_names"] == ["Catalog.Products"]
    assert filter_payload["data_references"] == ["Products.Ref:abc"]
    assert "native_method" not in payload
    assert "command" not in payload


@pytest.mark.asyncio
async def test_event_log_validates_filtered_identity_before_display_truncation(
    tmp_path: Path,
) -> None:
    runner = _Runner(
        {
            "ok": True,
            "kind": "event_log",
            "records": [
                {
                    "moment": "2026-09-18T10:30:00+00:00",
                    "level": "error",
                    "event_name": "_$Session$_.Start",
                    "application_name": "1C",
                    "user": "",
                    "session": "",
                    "transaction_status": None,
                    "metadata": "",
                    "comment": "",
                    "data": "",
                    "text_truncated": True,
                    "filter_identity": {
                        "application_name_sha256": hashlib.sha256(
                            "1cv8c".encode()
                        ).hexdigest(),
                    },
                }
            ],
            "truncated": True,
            "truncation_reasons": ["text_limit"],
        }
    )
    adapter = _adapter(_settings(tmp_path), runner=runner)

    result = await adapter.read_event_log(
        EventLogRequest(
            EventLogFilter(
                datetime(2026, 9, 18, 10, 0, tzinfo=UTC),
                application_names=("1CV8C",),
            ),
            EventLogLimits(max_records=1, max_text_chars=2, max_total_text_chars=2),
        )
    )

    assert result.succeeded
    assert result.value is not None
    assert result.value.records[0].application_name == "1C"


@pytest.mark.asyncio
async def test_event_log_rejects_records_outside_the_semantic_request(tmp_path: Path) -> None:
    runner = _Runner(
        {
            "ok": True,
            "kind": "event_log",
            "records": [
                {
                    "moment": "2026-09-18T09:59:59+00:00",
                    "level": "error",
                    "event_name": "_$Session$_.Start",
                    "application_name": "1CV8C",
                    "user": "",
                    "session": "1",
                    "transaction_status": None,
                    "metadata": "",
                    "comment": "",
                    "data": "",
                    "text_truncated": False,
                }
            ],
            "truncated": False,
            "truncation_reasons": [],
        }
    )
    adapter = _adapter(_settings(tmp_path), runner=runner)

    result = await adapter.read_event_log(
        EventLogRequest(
            EventLogFilter(
                datetime(2026, 9, 18, 10, 0, tzinfo=UTC),
                datetime(2026, 9, 18, 11, 0, tzinfo=UTC),
            )
        )
    )

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.INTERNAL


@pytest.mark.asyncio
async def test_timeout_and_cancellation_are_truthful_read_only_failures(tmp_path: Path) -> None:
    timeout = _adapter(
        _settings(tmp_path),
        runner=_Runner({}, ProcessOutcome(True, None, 1.0, timed_out=True)),
    )
    timed = await timeout.read_only_query(
        ReadOnlyQueryRequest("SELECT 1 AS Probe"),
        OperationControls(timeout_seconds=1),
    )
    assert timed.status is OperationStatus.FAILED
    assert timed.failure is not None
    assert timed.failure.kind is FailureKind.TIMEOUT

    unconfirmed = _adapter(
        _settings(tmp_path),
        runner=_Runner(
            {},
            ProcessOutcome(
                True,
                None,
                1.0,
                timed_out=True,
                termination_confirmed=False,
            ),
        ),
    )
    unsafe_retry = await unconfirmed.read_only_query(
        ReadOnlyQueryRequest("SELECT 1 AS Probe"),
        OperationControls(timeout_seconds=1),
    )
    assert unsafe_retry.status is OperationStatus.FAILED
    assert unsafe_retry.failure is not None
    assert unsafe_retry.failure.kind is FailureKind.INTERNAL
    assert unsafe_retry.failure.retryability is Retryability.AFTER_RECONCILIATION

    cancelled = _adapter(
        _settings(tmp_path),
        runner=_Runner({}, ProcessOutcome(True, None, 0.1, cancelled=True)),
    )
    stopped = await cancelled.read_event_log(
        EventLogRequest(EventLogFilter(datetime(2026, 9, 18, tzinfo=UTC))),
        OperationControls(timeout_seconds=1),
    )
    assert stopped.status is OperationStatus.CANCELLED
    assert stopped.failure is not None
    assert stopped.failure.kind is FailureKind.CANCELLED


def test_capabilities_fail_closed_without_disposable_test_or_powershell(tmp_path: Path) -> None:
    infobase = tmp_path / "run" / "ib"
    infobase.mkdir(parents=True)
    settings = OneCRuntimeDiagnosticsSettings(
        infobase,
        tmp_path / "evidence",
        "8.3.27.1644",
        False,
        tmp_path / "missing-onec-bin",
        tmp_path / "missing-powershell.exe",
    )
    adapter = _adapter(settings, runner=_Runner({}))
    query = adapter.capabilities().get(CapabilityName.READ_ONLY_QUERY)
    event_log = adapter.capabilities().get(CapabilityName.READ_EVENT_LOG)
    assert query is not None and not query.available
    assert event_log is not None and not event_log.available


@pytest.mark.asyncio
async def test_structured_bridge_failure_is_not_lost_to_process_status(tmp_path: Path) -> None:
    runner = _Runner(
        {
            "ok": False,
            "failure_kind": "platform_startup",
            "message": "COM connection failed",
        },
        ProcessOutcome(True, 1, 0.02),
    )
    adapter = _adapter(_settings(tmp_path), runner=runner)

    result = await adapter.read_only_query(
        ReadOnlyQueryRequest("SELECT 1 AS Probe"),
        OperationControls(timeout_seconds=5),
    )

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.PLATFORM_STARTUP
    assert "COM connection failed" in result.failure.message


@pytest.mark.asyncio
async def test_invalid_native_query_failure_is_non_retryable_and_preserves_diagnostics(
    tmp_path: Path,
) -> None:
    runner = _Runner(
        {
            "ok": False,
            "failure_kind": "invalid_input",
            "message": "1C query rejected: Syntax error near FROM",
        }
    )
    adapter = _adapter(_settings(tmp_path), runner=runner)

    result = await adapter.read_only_query(
        ReadOnlyQueryRequest("SELECT FROM"),
        OperationControls(timeout_seconds=5),
    )

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.INVALID_INPUT
    assert result.failure.retryability is Retryability.NEVER
    assert "Syntax error near FROM" in result.failure.message


@pytest.mark.asyncio
async def test_large_valid_json_artifact_is_sized_from_request_bounds(tmp_path: Path) -> None:
    cell_text = "Ж" * 16_384
    columns = [f"C{index}" for index in range(64)]
    runner = _Runner(
        {
            "ok": True,
            "kind": "query",
            "columns": columns,
            "rows": [
                [
                    {
                        "kind": "string",
                        "text": cell_text,
                        "truncated": False,
                        "full_sha256": None,
                    }
                    for _ in columns
                ]
            ],
            "truncated": False,
            "truncation_reasons": [],
        }
    )
    adapter = _adapter(_settings(tmp_path), runner=runner)

    result = await adapter.read_only_query(
        ReadOnlyQueryRequest(
            "SELECT 1 AS Probe",
            limits=QueryLimits(
                max_rows=1,
                max_columns=64,
                max_cell_chars=16_384,
                max_result_text_chars=64 * 16_384,
            ),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.succeeded
    assert result.value is not None
    assert len(result.value.rows[0].cells) == 64


@pytest.mark.asyncio
async def test_native_json_cannot_exceed_request_specific_query_bounds(tmp_path: Path) -> None:
    runner = _Runner(
        {
            "ok": True,
            "kind": "query",
            "columns": ["A", "B"],
            "rows": [],
            "truncated": False,
            "truncation_reasons": [],
        }
    )
    adapter = _adapter(_settings(tmp_path), runner=runner)
    result = await adapter.read_only_query(
        ReadOnlyQueryRequest(
            "SELECT 1 AS A",
            limits=QueryLimits(max_columns=1),
        ),
        OperationControls(timeout_seconds=5),
    )
    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.INTERNAL


@pytest.mark.asyncio
async def test_native_json_requires_real_booleans_and_event_text_bounds(tmp_path: Path) -> None:
    runner = _Runner(
        {
            "ok": True,
            "kind": "event_log",
            "records": [
                {
                    "moment": "2026-09-18T10:30:00+00:00",
                    "level": "error",
                    "event_name": "_$Session$_.Start",
                    "application_name": "too-long",
                    "user": "",
                    "session": "",
                    "transaction_status": None,
                    "metadata": "",
                    "comment": "",
                    "data": "",
                    "text_truncated": "false",
                }
            ],
            "truncated": False,
            "truncation_reasons": [],
        }
    )
    adapter = _adapter(_settings(tmp_path), runner=runner)
    result = await adapter.read_event_log(
        EventLogRequest(
            EventLogFilter(datetime(2026, 9, 18, tzinfo=UTC)),
            EventLogLimits(max_records=1, max_text_chars=4, max_total_text_chars=16),
        ),
        OperationControls(timeout_seconds=5),
    )
    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.INTERNAL
