from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tools.backends import BackendTrust
from tools.onec import CapabilityName, MutationEffect
from tools.runtime_diagnostics import (
    EventLogFilter,
    EventLogLevel,
    EventLogLimits,
    EventLogRequest,
    QueryCell,
    QueryLimits,
    QueryParameter,
    QueryValueKind,
    ReadOnlyQueryRequest,
    fingerprint_text,
    repository_runtime_diagnostics_identity,
    runtime_diagnostic_capabilities,
    validate_read_only_query,
)


def test_runtime_diagnostic_capabilities_are_read_only_and_backend_identified() -> None:
    manifest = runtime_diagnostic_capabilities()
    query = manifest.require(CapabilityName.READ_ONLY_QUERY)
    event_log = manifest.require(CapabilityName.READ_EVENT_LOG)
    assert query.mutation_effect is MutationEffect.READ_ONLY
    assert event_log.mutation_effect is MutationEffect.READ_ONLY
    assert query.supports_cancellation
    assert event_log.supports_cancellation

    identity = repository_runtime_diagnostics_identity("8.3.27.1644")
    assert identity.backend_id == "official-com-diagnostics"
    assert identity.trust is BackendTrust.OFFICIAL


@pytest.mark.parametrize(
    "query",
    (
        "SELECT 1 AS ProbeValue",
        "ВЫБРАТЬ 1 КАК Значение",
        'ВЫБРАТЬ "INTO; -- not code" КАК Текст',
        "SELECT Field FROM Catalog.Products WHERE Field = &Value",
    ),
)
def test_read_only_query_validator_accepts_single_select_semantics(query: str) -> None:
    assert validate_read_only_query(query) == query


@pytest.mark.parametrize(
    "query",
    (
        "",
        "DELETE FROM Catalog.Products",
        "UPDATE Catalog.Products SET X = 1",
        "SELECT 1; SELECT 2",
        "SELECT 1 INTO Temp",
        "ВЫБРАТЬ 1 ПОМЕСТИТЬ Временная",
        "SELECT 1 FOR UPDATE",
        "ВЫБРАТЬ 1 ДЛЯ ИЗМЕНЕНИЯ",
        "SELECT 1 -- comment",
        "SELECT 1 /* comment */",
        'SELECT "unterminated',
    ),
)
def test_read_only_query_validator_rejects_mutating_batch_locking_and_ambiguous_text(
    query: str,
) -> None:
    with pytest.raises(ValueError):
        validate_read_only_query(query)


def test_query_request_bounds_parameters_rows_columns_and_cells() -> None:
    request = ReadOnlyQueryRequest(
        "SELECT &Value AS Value",
        (QueryParameter("Value", 42),),
        QueryLimits(
            max_query_chars=256,
            max_parameters=2,
            max_rows=10,
            max_columns=4,
            max_cell_chars=32,
            max_result_text_chars=128,
        ),
    )
    assert request.parameters[0].value == 42

    with pytest.raises(ValueError):
        ReadOnlyQueryRequest(
            "SELECT 1",
            (QueryParameter("Value", 1), QueryParameter("value", 2)),
        )
    with pytest.raises(ValueError):
        QueryLimits(max_rows=0)
    with pytest.raises(ValueError, match="structural cell budget"):
        QueryLimits(max_rows=10_000, max_columns=256)
    QueryLimits(max_rows=256, max_columns=64)
    with pytest.raises(ValueError):
        QueryParameter("Bad.Name", 1)
    with pytest.raises(ValueError):
        QueryParameter("Value", float("inf"))
    QueryParameter("Value", (1 << 63) - 1)
    QueryParameter("Value", -(1 << 63))
    with pytest.raises(ValueError, match="integer parameter"):
        QueryParameter("Value", 1 << 63)
    with pytest.raises(ValueError, match="integer parameter"):
        QueryParameter("Value", -(1 << 63) - 1)

    digest = fingerprint_text("long value")
    cell = QueryCell(QueryValueKind.STRING, "long", truncated=True, full_sha256=digest)
    assert cell.full_sha256 == digest
    with pytest.raises(ValueError):
        QueryCell(QueryValueKind.STRING, "truncated", truncated=True)


def test_event_log_filter_requires_bounded_aware_semantic_values() -> None:
    start = datetime(2026, 9, 18, 10, 0, tzinfo=UTC)
    end = datetime(2026, 9, 18, 11, 0, tzinfo=UTC)
    request = EventLogRequest(
        EventLogFilter(
            start,
            end,
            levels=(EventLogLevel.ERROR, EventLogLevel.WARNING),
            event_names=("_$Session$_.Start",),
            application_names=("1CV8C",),
            session="session-1",
            metadata_names=("Catalog.Products",),
            data_references=("Products.Ref:abc",),
        ),
        EventLogLimits(max_records=20, max_text_chars=512, max_total_text_chars=4096),
    )
    assert request.filter.start == start

    with pytest.raises(ValueError):
        EventLogFilter(end, start)
    with pytest.raises(ValueError):
        EventLogFilter(start.replace(tzinfo=None))
    with pytest.raises(ValueError):
        EventLogFilter(start, levels=(EventLogLevel.ERROR, EventLogLevel.ERROR))
    with pytest.raises(ValueError):
        EventLogFilter(start, event_names=("bad event with spaces",))


def test_query_and_event_log_are_value_required_read_only_operation_names() -> None:
    manifest = runtime_diagnostic_capabilities()
    assert {item.name for item in manifest.capabilities} == {
        CapabilityName.READ_ONLY_QUERY,
        CapabilityName.READ_EVENT_LOG,
    }


def test_results_require_backend_provenance() -> None:
    from tools.runtime_diagnostics import (
        EventLogResult,
        QueryColumn,
        ReadOnlyQueryResult,
    )

    identity = repository_runtime_diagnostics_identity("8.3.27.1644")
    query = ReadOnlyQueryResult(identity, (QueryColumn("Value"),), ())
    events = EventLogResult(identity, ())
    assert query.backend == identity
    assert events.backend == identity


def test_model_argument_helpers_share_query_and_event_log_validation() -> None:
    from tools.runtime_diagnostics import (
        event_log_request_from_arguments,
        read_only_query_request_from_arguments,
    )

    query = read_only_query_request_from_arguments({"text": "SELECT 1 AS Probe"})
    assert query.text == "SELECT 1 AS Probe"
    with pytest.raises(ValueError):
        read_only_query_request_from_arguments({"text": "SELECT 1; SELECT 2"})

    event = event_log_request_from_arguments(
        {
            "start": "2026-09-18T10:00:00+00:00",
            "end": "2026-09-18T11:00:00+00:00",
            "levels": ["error"],
            "event_names": ["_$Session$_.Start"],
            "metadata_names": ["Catalog.Products"],
            "data_references": ["Products.Ref:abc"],
            "max_records": 25,
        }
    )
    assert event.limits.max_records == 25
    assert event.filter.levels == (EventLogLevel.ERROR,)
    assert event.filter.metadata_names == ("Catalog.Products",)
    assert event.filter.data_references == ("Products.Ref:abc",)


def test_query_parameters_must_exactly_match_query_references() -> None:
    ReadOnlyQueryRequest(
        "SELECT &Value AS Value",
        (QueryParameter("Value", 1),),
    )
    with pytest.raises(ValueError):
        ReadOnlyQueryRequest("SELECT &Missing AS Value")
    with pytest.raises(ValueError):
        ReadOnlyQueryRequest(
            "SELECT 1 AS Value",
            (QueryParameter("Unused", 1),),
        )


def test_event_log_hard_record_bound_matches_native_bounded_design() -> None:
    EventLogLimits(max_records=1_000)
    with pytest.raises(ValueError):
        EventLogLimits(max_records=1_001)
