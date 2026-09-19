from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from integrations.onec_runtime_diagnostics import (
    OneCRuntimeDiagnosticsSettings,
    PowerShellComRuntimeDiagnostics,
)
from tests.integration.onec_baseline import OneCTestBaseline
from tools.onec import (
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
    ReadOnlyQueryRequest,
)


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_runtime_diagnostics_query_rejection_and_event_log_on_disposable_test(
    tmp_path: Path,
    onec_testconfiguration_baseline: OneCTestBaseline,
) -> None:
    baseline = onec_testconfiguration_baseline
    run_root = tmp_path / "runtime-diagnostics-run"
    run_root.mkdir()
    (run_root / ".onec-ai-disposable-test").write_text(
        "onec-ai-disposable-test-v1\n",
        encoding="utf-8",
    )
    infobase = baseline.clone_to(run_root / "infobase")
    evidence = tmp_path / "runtime-diagnostics-evidence"
    adapter = PowerShellComRuntimeDiagnostics(
        OneCRuntimeDiagnosticsSettings(
            infobase,
            evidence,
            baseline.executable.parent.parent.name or "configured-platform",
            True,
            baseline.executable.parent,
        )
    )
    controls = OperationControls(timeout_seconds=90)

    try:
        query = await adapter.read_only_query(
            ReadOnlyQueryRequest(
                "SELECT 1 AS ProbeValue",
                limits=QueryLimits(
                    max_query_chars=256,
                    max_parameters=2,
                    max_rows=4,
                    max_columns=4,
                    max_cell_chars=64,
                    max_result_text_chars=256,
                ),
            ),
            controls,
        )
        assert query.status is OperationStatus.SUCCEEDED
        assert query.value is not None
        assert [item.name for item in query.value.columns] == ["ProbeValue"]
        assert len(query.value.rows) == 1
        assert query.value.rows[0].cells[0].text == "1"
        assert query.value.backend.backend_id == "official-com-diagnostics"
        assert any(item.kind is EvidenceKind.NATIVE_RESULT for item in query.evidence)

        budgeted_query = await adapter.read_only_query(
            ReadOnlyQueryRequest(
                'SELECT "abcdef" AS ProbeValue',
                limits=QueryLimits(
                    max_query_chars=256,
                    max_parameters=2,
                    max_rows=4,
                    max_columns=4,
                    max_cell_chars=64,
                    max_result_text_chars=4,
                ),
            ),
            controls,
        )
        assert budgeted_query.status is OperationStatus.SUCCEEDED
        assert budgeted_query.value is not None
        assert budgeted_query.value.truncated
        assert budgeted_query.value.truncation_reasons == ("result_text_limit",)
        assert budgeted_query.value.rows[0].cells[0].text == "abcd"
        assert budgeted_query.value.rows[0].cells[0].truncated

        with pytest.raises(ValueError):
            ReadOnlyQueryRequest("SELECT 1; DELETE FROM Catalog.Products")

        invalid_query = await adapter.read_only_query(
            ReadOnlyQueryRequest("SELECT FROM"),
            controls,
        )
        assert invalid_query.status is OperationStatus.FAILED
        assert invalid_query.failure is not None
        assert invalid_query.failure.kind is FailureKind.INVALID_INPUT
        assert invalid_query.failure.retryability is Retryability.NEVER
        assert invalid_query.failure.message.startswith("1C query rejected: ")

        now = datetime.now(UTC)
        event_log = await adapter.read_event_log(
            EventLogRequest(
                EventLogFilter(now - timedelta(days=1), now + timedelta(minutes=1)),
                EventLogLimits(
                    max_records=20,
                    max_text_chars=512,
                    max_total_text_chars=4096,
                ),
            ),
            controls,
        )
        assert event_log.status is OperationStatus.SUCCEEDED
        assert event_log.value is not None
        assert len(event_log.value.records) <= 20
        assert event_log.value.backend.backend_id == "official-com-diagnostics"
        assert any(item.kind is EvidenceKind.NATIVE_RESULT for item in event_log.evidence)
    finally:
        shutil.rmtree(run_root, ignore_errors=False)

    assert not run_root.exists()
