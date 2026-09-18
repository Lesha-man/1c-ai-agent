from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from integrations import techlog as techlog_integration
from integrations.techlog import (
    RepositoryTechLogAnalyzerSettings,
    RepositoryTechnologicalLogAnalyzer,
)
from tools.onec import OperationControls, OperationStatus, Retryability, SourcePath
from tools.techlog import (
    TechLogAnalysisRequest,
    TechLogCategory,
    TechLogFailureKind,
    TechLogFilter,
    TechLogLimits,
)


class _CancelAfter:
    def __init__(self, checks: int) -> None:
        self.remaining = checks

    @property
    def is_cancelled(self) -> bool:
        self.remaining -= 1
        return self.remaining <= 0


class _TickClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        self.value += 1.0
        return self.value


def _analyzer(
    tmp_path: Path,
    *,
    excerpts: bool = False,
) -> tuple[RepositoryTechnologicalLogAnalyzer, Path]:
    root = tmp_path / "owned"
    root.mkdir()
    settings = RepositoryTechLogAnalyzerSettings(
        root,
        allow_sensitive_text_excerpts=excerpts,
    )
    return RepositoryTechnologicalLogAnalyzer(settings), settings.owned_root


def _write_log(root: Path, relative: str, content: bytes) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


@pytest.mark.asyncio
async def test_normalizes_high_value_events_without_leaking_sensitive_text(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    _write_log(
        root,
        "rphost/24010101.log",
        (
            b"11:34.653004-793936992,CALL,1,process=rphost,p:processName=MY_BASE,"
            b"t:clientID=3154,Usr=Ivanov\n"
            b"11:35.000001-2500,EXCP,2,process=rphost,t:clientID=3154,"
            b"exception='boom, secret',Context='Procedure Secret()'\n"
            b"11:35.010000-3000,TLOCK,2,t:clientID=3154,Locks='Catalog.Products'\n"
            b"11:35.020000-4000,TDEADLOCK,2,t:clientID=3154\n"
            b"11:35.030000-5000,SDBL,2,t:clientID=3154,"
            b"Sql='select * from private_table where id=7',Database='srv\\db'\n"
        ),
    )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(SourcePath("rphost")),
        OperationControls(timeout_seconds=5),
    )

    assert result.succeeded
    assert result.analysis is not None
    analysis = result.analysis
    assert analysis.records_scanned == 5
    assert len(analysis.events) == 5
    by_name = {item.event_name: item for item in analysis.events}
    assert TechLogCategory.SLOW in by_name["CALL"].categories
    assert TechLogCategory.ERROR in by_name["EXCP"].categories
    assert TechLogCategory.LOCK in by_name["TLOCK"].categories
    assert TechLogCategory.DEADLOCK in by_name["TDEADLOCK"].categories
    assert TechLogCategory.DATABASE in by_name["SDBL"].categories
    assert by_name["CALL"].duration_us == 793936992
    assert by_name["CALL"].duration_ms == pytest.approx(793936.992)
    assert by_name["EXCP"].message_sha256 is not None
    assert by_name["EXCP"].message_excerpt is None
    assert by_name["SDBL"].sql_sha256 is not None
    assert by_name["SDBL"].sql_excerpt is None
    serialized = repr(result)
    assert "private_table" not in serialized
    assert "Procedure Secret" not in serialized
    assert by_name["EXCP"].correlations[0].value_sha256 == hashlib.sha256(b"3154").hexdigest()
    assert analysis.source_files[0].complete
    assert analysis.source_files[0].source_sha256 is not None
    assert result.backend_identity.backend_id == "repository-techlog"
    assert result.parser_version == "techlog-parser-v1"


@pytest.mark.asyncio
async def test_sensitive_excerpts_require_trusted_backend_setting_and_stay_bounded(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path, excerpts=True)
    _write_log(
        root,
        "trace.log",
        ("00:00.000001-1,EXCP,0,t:clientID=1,exception='" + "x" * 200 + "'\n").encode(),
    )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("trace.log"),
            limits=TechLogLimits(max_output_text_chars=32),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.analysis is not None
    event = result.analysis.events[0]
    assert event.message_excerpt is not None
    assert len(event.message_excerpt) == 32
    assert result.analysis.truncated
    assert "output_text_limit" in result.analysis.truncation_reasons


@pytest.mark.asyncio
async def test_multiline_context_and_ambiguous_correlation_remain_explicit(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    _write_log(
        root,
        "trace.log",
        (
            b"00:00.000001-50,EXCP,1,t:clientID=1,t:clientID=2,"
            b"Context='first line\n"
            b"second,line'\n"
            b"00:00.000002-10,QERR,1,Descr='no correlation'\n"
        ),
    )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(SourcePath("trace.log")),
        OperationControls(timeout_seconds=5),
    )

    assert result.analysis is not None
    first, second = result.analysis.events
    assert first.correlation_ambiguous
    assert not first.correlation_incomplete
    assert second.correlation_incomplete
    assert result.analysis.correlations_ambiguous == 1
    assert result.analysis.correlations_incomplete == 1


@pytest.mark.asyncio
async def test_malformed_record_and_unknown_fields_are_bounded_not_fabricated(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    _write_log(
        root,
        "trace.log",
        (
            b"garbage before first event\n"
            b"00:00.000001-10,EXCP,0,t:clientID=1,"
            b"UnknownA=one,UnknownB=two,Context='unterminated\n"
        ),
    )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("trace.log"),
            limits=TechLogLimits(max_unknown_fields_per_event=1),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.analysis is not None
    assert result.analysis.malformed_records >= 2
    event = result.analysis.events[0]
    assert event.parse_incomplete
    assert len(event.unknown_fields) == 1
    assert event.unknown_fields_truncated
    assert result.analysis.truncated
    assert "unknown_field_limit" in result.analysis.truncation_reasons
    assert any(item.code == "techlog.malformed-records" for item in result.diagnostics)


@pytest.mark.asyncio
async def test_event_limit_reports_truncation_and_partial_source_fingerprint(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    _write_log(
        root,
        "trace.log",
        "".join(
            f"00:00.{index:06d}-1000,EXCP,0,t:clientID={index}\n" for index in range(1, 10)
        ).encode(),
    )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("trace.log"),
            limits=TechLogLimits(max_records=3, max_events=2, max_bytes=4096),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.analysis is not None
    assert len(result.analysis.events) == 2
    assert result.analysis.truncated
    assert "event_limit" in result.analysis.truncation_reasons
    assert not result.analysis.source_files[0].complete
    assert result.analysis.source_files[0].source_sha256 is None


@pytest.mark.asyncio
async def test_directory_file_limit_is_deterministic_and_tree_is_fully_validated(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    for index in range(3):
        _write_log(
            root,
            f"d/{index}.log",
            f"00:00.00000{index + 1}-10,EXCP,0,t:clientID={index}\n".encode(),
        )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("d"),
            limits=TechLogLimits(max_files=2),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.analysis is not None
    assert result.analysis.files_discovered == 3
    assert [item.path.value for item in result.analysis.source_files] == [
        "d/0.log",
        "d/1.log",
    ]
    assert result.analysis.truncation_reasons == ("file_limit",)


@pytest.mark.asyncio
async def test_invalid_utf8_and_unsupported_file_fail_read_only(tmp_path: Path) -> None:
    analyzer, root = _analyzer(tmp_path)
    _write_log(root, "bad.log", b"\xff\xfe\x00")
    _write_log(root, "other.txt", b"text")

    bad = await analyzer.analyze(
        TechLogAnalysisRequest(SourcePath("bad.log")),
        OperationControls(timeout_seconds=5),
    )
    unsupported = await analyzer.analyze(
        TechLogAnalysisRequest(SourcePath("other.txt")),
        OperationControls(timeout_seconds=5),
    )

    assert bad.status is OperationStatus.FAILED
    assert bad.failure is not None
    assert bad.failure.kind is TechLogFailureKind.FORMAT
    assert bad.failure.mutation_state.value == "not_mutated"
    assert unsupported.failure is not None
    assert unsupported.failure.kind is TechLogFailureKind.SOURCE_VALIDATION


@pytest.mark.asyncio
async def test_directory_entry_bound_fails_before_partial_trust(tmp_path: Path) -> None:
    analyzer, root = _analyzer(tmp_path)
    for index in range(3):
        _write_log(
            root,
            f"d/{index}.log",
            f"00:00.00000{index + 1}-10,EXCP,0\n".encode(),
        )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("d"),
            limits=TechLogLimits(max_directory_entries=2),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.failure is not None
    assert result.failure.kind is TechLogFailureKind.SOURCE_VALIDATION
    assert result.failure.retryability is Retryability.NEVER


@pytest.mark.asyncio
async def test_symlink_escape_is_rejected_when_platform_supports_symlinks(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    outside = tmp_path / "outside.log"
    outside.write_text("00:00.000001-1,EXCP,0\n", encoding="utf-8")
    link = root / "escape.log"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable")

    result = await analyzer.analyze(
        TechLogAnalysisRequest(SourcePath("escape.log")),
        OperationControls(timeout_seconds=5),
    )

    assert result.failure is not None
    assert result.failure.kind is TechLogFailureKind.SOURCE_VALIDATION


@pytest.mark.asyncio
async def test_timeout_and_cancellation_close_source_and_never_report_mutation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "owned"
    root.mkdir()
    path = _write_log(
        root,
        "trace.log",
        "".join(
            f"00:00.{index % 1_000_000:06d}-10,EXCP,0,t:clientID={index}\n" for index in range(500)
        ).encode(),
    )

    timeout_analyzer = RepositoryTechnologicalLogAnalyzer(
        RepositoryTechLogAnalyzerSettings(root),
        clock=_TickClock(),
    )
    timeout = await timeout_analyzer.analyze(
        TechLogAnalysisRequest(SourcePath("trace.log")),
        OperationControls(timeout_seconds=0.5),
    )
    assert timeout.failure is not None
    assert timeout.failure.kind is TechLogFailureKind.TIMEOUT
    assert timeout.failure.retryability is Retryability.SAFE
    assert timeout.failure.mutation_state.value == "not_mutated"

    cancelled = await RepositoryTechnologicalLogAnalyzer(
        RepositoryTechLogAnalyzerSettings(root)
    ).analyze(
        TechLogAnalysisRequest(SourcePath("trace.log")),
        OperationControls(timeout_seconds=5, cancellation=_CancelAfter(5)),
    )
    assert cancelled.status is OperationStatus.CANCELLED
    assert cancelled.failure is not None
    assert cancelled.failure.kind is TechLogFailureKind.CANCELLED
    assert cancelled.failure.mutation_state.value == "not_mutated"

    path.unlink()
    assert not path.exists()


def test_contract_rejects_unbounded_or_ambiguous_requests() -> None:
    with pytest.raises(ValueError):
        TechLogLimits(max_files=0)
    with pytest.raises(ValueError):
        TechLogLimits(max_bytes=2 * 1024 * 1024 * 1024)
    with pytest.raises(ValueError):
        TechLogFilter(categories=())
    with pytest.raises(ValueError):
        TechLogFilter(event_names=("CALL", "call"))


@pytest.mark.asyncio
async def test_open_time_symlink_substitution_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    source = _write_log(root, "race.log", b"00:00.000001-1,EXCP,0\n")
    outside = tmp_path / "outside-race.log"
    outside.write_text(
        "00:00.000001-1,EXCP,0,Context='outside secret'\n",
        encoding="utf-8",
    )
    original_open = techlog_integration._open_readonly_descriptor
    swapped = False

    def substitute_then_open(path: Path, expected: os.stat_result) -> int:
        nonlocal swapped
        if not swapped and path == source:
            try:
                source.unlink()
                source.symlink_to(outside)
            except (OSError, NotImplementedError):
                pytest.skip("symlink substitution is unavailable")
            swapped = True
        return original_open(path, expected)

    monkeypatch.setattr(
        techlog_integration,
        "_open_readonly_descriptor",
        substitute_then_open,
    )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(SourcePath("race.log")),
        OperationControls(timeout_seconds=5),
    )

    assert result.failure is not None
    assert result.failure.kind is TechLogFailureKind.SOURCE_VALIDATION
    assert "outside secret" not in repr(result)


@pytest.mark.asyncio
async def test_server_context_name_is_hashed_not_exposed_as_raw_process(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    _write_log(
        root,
        "context.log",
        b"00:00.000001-1,QERR,0,p:processName=PRIVATE_BASE,Descr='failure'\n",
    )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(SourcePath("context.log")),
        OperationControls(timeout_seconds=5),
    )

    assert result.analysis is not None
    event = result.analysis.events[0]
    assert event.process is None
    context = next(item for item in event.correlations if item.key == "p:processname")
    assert context.value_sha256 == hashlib.sha256(b"PRIVATE_BASE").hexdigest()
    assert "PRIVATE_BASE" not in repr(result)


@pytest.mark.asyncio
async def test_field_record_and_correlation_limits_are_explicit_not_ambiguous(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    _write_log(
        root,
        "limits.log",
        (
            "00:00.000001-1,EXCP,0,t:clientID=1,session=2,callid=3,"
            "UnknownA=1,UnknownB=2,Context='" + "x" * 256 + "'\n"
        ).encode(),
    )

    correlation_limited = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("limits.log"),
            limits=TechLogLimits(max_correlations_per_event=1),
        ),
        OperationControls(timeout_seconds=5),
    )
    assert correlation_limited.analysis is not None
    event = correlation_limited.analysis.events[0]
    assert event.correlations_truncated
    assert not event.correlation_ambiguous
    assert "correlation_limit" in correlation_limited.analysis.truncation_reasons

    field_limited = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("limits.log"),
            limits=TechLogLimits(max_fields_per_record=2),
        ),
        OperationControls(timeout_seconds=5),
    )
    assert field_limited.analysis is not None
    assert field_limited.analysis.events[0].parse_incomplete
    assert "field_limit" in field_limited.analysis.truncation_reasons

    record_limited = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("limits.log"),
            limits=TechLogLimits(max_record_bytes=64),
        ),
        OperationControls(timeout_seconds=5),
    )
    assert record_limited.analysis is not None
    assert record_limited.analysis.events[0].parse_incomplete
    assert "record_size_limit" in record_limited.analysis.truncation_reasons


@pytest.mark.asyncio
async def test_hard_linked_trace_is_rejected_when_platform_supports_hardlinks(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    outside = tmp_path / "outside-hardlink.log"
    outside.write_text("00:00.000001-1,EXCP,0\n", encoding="utf-8")
    linked = root / "linked.log"
    try:
        linked.hardlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("hard links are unavailable")

    result = await analyzer.analyze(
        TechLogAnalysisRequest(SourcePath("linked.log")),
        OperationControls(timeout_seconds=5),
    )

    assert result.failure is not None
    assert result.failure.kind is TechLogFailureKind.SOURCE_VALIDATION


@pytest.mark.asyncio
async def test_unsafe_raw_process_value_is_not_exposed(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    _write_log(
        root,
        "process.log",
        b"00:00.000001-1,QERR,0,process='C:\\private\\rphost.exe',Descr='failure'\n",
    )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(SourcePath("process.log")),
        OperationControls(timeout_seconds=5),
    )

    assert result.analysis is not None
    assert result.analysis.events[0].process is None
    assert "C:\\private" not in repr(result)


@pytest.mark.asyncio
async def test_invalid_moment_and_unsafe_field_name_do_not_become_fabricated_evidence(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    _write_log(
        root,
        "invalid-fields.log",
        (
            b"99:99.000001-1,EXCP,0,t:clientID=ignored\n"
            b"00:00.000002-1,EXCP,0,t:clientID=1,bad\x00key=secret,Descr='failure'\n"
        ),
    )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(SourcePath("invalid-fields.log")),
        OperationControls(timeout_seconds=5),
    )

    assert result.analysis is not None
    assert result.analysis.records_scanned == 1
    assert result.analysis.malformed_records >= 2
    event = result.analysis.events[0]
    assert event.parse_incomplete
    assert all("\x00" not in item for item in event.unknown_fields)
    assert "secret" not in repr(result)


@pytest.mark.asyncio
async def test_event_limit_keeps_full_source_hash_when_all_bytes_were_read(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    path = _write_log(
        root,
        "final-event-limit.log",
        (b"00:00.000001-1,EXCP,0,t:clientID=1\n00:00.000002-1,EXCP,0,t:clientID=2\n"),
    )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("final-event-limit.log"),
            limits=TechLogLimits(max_events=1),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.analysis is not None
    source = result.analysis.source_files[0]
    assert source.scanned_bytes == path.stat().st_size
    assert source.complete
    assert source.source_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert "event_limit" in result.analysis.truncation_reasons


@pytest.mark.asyncio
async def test_utf8_character_split_at_record_read_bound_is_not_false_format_failure(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    prefix = "00:00.000001-1,EXCP,0,t:clientID=1,Descr='"
    pad_bytes = 64 - len(prefix.encode("utf-8"))
    assert pad_bytes > 0
    content = (prefix + ("x" * pad_bytes) + "Я'\n").encode("utf-8")
    _write_log(root, "utf8-boundary.log", content)

    result = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("utf8-boundary.log"),
            limits=TechLogLimits(max_record_bytes=64),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.status is OperationStatus.SUCCEEDED
    assert result.analysis is not None
    assert result.analysis.events[0].parse_incomplete
    assert "record_size_limit" in result.analysis.truncation_reasons


@pytest.mark.asyncio
async def test_byte_limit_mid_utf8_character_is_truncation_not_format_failure(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    prefix = "00:00.000001-1,EXCP,0,t:clientID=1,Descr='"
    before_multibyte = len(prefix.encode("utf-8")) + 8
    content = (prefix + ("x" * 8) + "Я'\n").encode("utf-8")
    _write_log(root, "utf8-byte-limit.log", content)

    result = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("utf8-byte-limit.log"),
            limits=TechLogLimits(max_bytes=before_multibyte + 1),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.status is OperationStatus.SUCCEEDED
    assert result.analysis is not None
    assert result.analysis.events[0].parse_incomplete
    assert "byte_limit" in result.analysis.truncation_reasons


@pytest.mark.asyncio
async def test_field_limit_is_enforced_while_tokenizing_large_fragment_count(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    fields = ",".join(f"k{index}=v" for index in range(20_000))
    _write_log(
        root,
        "many-fields.log",
        f"00:00.000001-1,EXCP,0,{fields}\n".encode(),
    )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("many-fields.log"),
            limits=TechLogLimits(max_fields_per_record=2, max_record_bytes=512 * 1024),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.analysis is not None
    assert result.analysis.events[0].parse_incomplete
    assert "field_limit" in result.analysis.truncation_reasons
    assert len(result.analysis.events[0].unknown_fields) <= 2


@pytest.mark.asyncio
async def test_header_shaped_text_inside_open_multiline_quote_is_not_fabricated_event(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    _write_log(
        root,
        "quoted-header.log",
        (
            b"00:00.000001-1,EXCP,0,t:clientID=1,Context='first line\n"
            b"00:00.000002-999999,SDBL,9,Sql='fabricated secret'\n"
            b"last line'\n"
            b"00:00.000003-1,QERR,0,t:clientID=2,Descr='real second event'\n"
        ),
    )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(SourcePath("quoted-header.log")),
        OperationControls(timeout_seconds=5),
    )

    assert result.analysis is not None
    assert [event.event_name for event in result.analysis.events] == ["EXCP", "QERR"]
    assert "fabricated secret" not in repr(result)


@pytest.mark.asyncio
async def test_split_physical_line_continuation_cannot_become_new_header(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    prefix = b"00:00.000001-1,EXCP,0,Descr=" + (b"x" * 32)
    embedded = b"00:00.000002-999999,SDBL,9,Sql='fabricated'\n"
    _write_log(root, "split-line.log", prefix + embedded)

    result = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("split-line.log"),
            limits=TechLogLimits(max_record_bytes=48),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.analysis is not None
    assert [event.event_name for event in result.analysis.events] == ["EXCP"]
    assert "fabricated" not in repr(result)


@pytest.mark.asyncio
async def test_casefold_tie_uses_original_portable_path_as_deterministic_tiebreaker(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    upper = _write_log(root, "d/A.log", b"00:00.000001-1,EXCP,0\n")
    lower = root / "d" / "a.log"
    try:
        lower.write_bytes(b"00:00.000002-1,QERR,0\n")
    except OSError:
        pytest.skip("filesystem does not allow case-distinct paths")
    if upper.samefile(lower):
        pytest.skip("filesystem is case-insensitive")

    result = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("d"),
            limits=TechLogLimits(max_files=1),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.analysis is not None
    assert [item.path.value for item in result.analysis.source_files] == ["d/A.log"]


@pytest.mark.asyncio
async def test_exact_byte_bound_is_complete_not_truncated(tmp_path: Path) -> None:
    analyzer, root = _analyzer(tmp_path)
    content = b"00:00.000001-1,EXCP,0,t:clientID=1\n"
    path = _write_log(root, "exact.log", content)

    result = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("exact.log"),
            limits=TechLogLimits(max_bytes=len(content)),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.analysis is not None
    assert not result.analysis.truncated
    source = result.analysis.source_files[0]
    assert source.complete
    assert source.scanned_bytes == path.stat().st_size


@pytest.mark.asyncio
async def test_nonportable_discovered_log_name_is_terminal_source_validation(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    invalid = root / "d" / "bad:name.log"
    invalid.parent.mkdir()
    try:
        invalid.write_bytes(b"00:00.000001-1,EXCP,0\n")
    except OSError:
        pytest.skip("filesystem does not allow Windows-nonportable file names")

    result = await analyzer.analyze(
        TechLogAnalysisRequest(SourcePath("d")),
        OperationControls(timeout_seconds=5),
    )

    assert result.failure is not None
    assert result.failure.kind is TechLogFailureKind.SOURCE_VALIDATION
    assert result.failure.retryability is Retryability.NEVER


@pytest.mark.asyncio
async def test_hardlink_added_during_open_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    source = _write_log(root, "link-race.log", b"00:00.000001-1,EXCP,0\n")
    alias = tmp_path / "outside-link-race.log"
    original_open = techlog_integration._open_readonly_descriptor

    def add_link_then_open(path: Path, expected: os.stat_result) -> int:
        try:
            alias.hardlink_to(source)
        except (OSError, NotImplementedError):
            pytest.skip("hard links are unavailable")
        return original_open(path, expected)

    monkeypatch.setattr(
        techlog_integration,
        "_open_readonly_descriptor",
        add_link_then_open,
    )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(SourcePath("link-race.log")),
        OperationControls(timeout_seconds=5),
    )

    assert result.failure is not None
    assert result.failure.kind is TechLogFailureKind.SOURCE_VALIDATION


@pytest.mark.asyncio
async def test_hardlink_added_after_open_is_rejected_by_post_read_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    source = _write_log(root, "post-link-race.log", b"00:00.000001-1,EXCP,0\n")
    alias = tmp_path / "outside-post-link-race.log"
    original_open = techlog_integration._open_readonly_descriptor

    def open_then_add_link(path: Path, expected: os.stat_result) -> int:
        descriptor = original_open(path, expected)
        try:
            alias.hardlink_to(source)
        except (OSError, NotImplementedError):
            os.close(descriptor)
            pytest.skip("hard links are unavailable")
        return descriptor

    monkeypatch.setattr(
        techlog_integration,
        "_open_readonly_descriptor",
        open_then_add_link,
    )

    result = await analyzer.analyze(
        TechLogAnalysisRequest(SourcePath("post-link-race.log")),
        OperationControls(timeout_seconds=5),
    )

    assert result.failure is not None
    assert result.failure.kind is TechLogFailureKind.SOURCE_VALIDATION


def test_descriptor_is_closed_when_fstat_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, root = _analyzer(tmp_path)
    source = _write_log(root, "fstat-failure.log", b"00:00.000001-1,EXCP,0\n")
    expected_stat = source.lstat()
    original_fstat = techlog_integration.os.fstat
    original_close = techlog_integration.os.close
    closed: list[int] = []

    def failing_fstat(descriptor: int) -> os.stat_result:
        del descriptor
        raise OSError("synthetic fstat failure")

    def recording_close(descriptor: int) -> None:
        closed.append(descriptor)
        original_close(descriptor)

    monkeypatch.setattr(techlog_integration.os, "fstat", failing_fstat)
    monkeypatch.setattr(techlog_integration.os, "close", recording_close)

    with pytest.raises(Exception, match="identity cannot be verified"):
        techlog_integration._open_readonly_descriptor(source, expected_stat)

    assert len(closed) == 1
    monkeypatch.setattr(techlog_integration.os, "fstat", original_fstat)


@pytest.mark.asyncio
async def test_crlf_split_between_carriage_return_and_newline_stays_same_physical_line(
    tmp_path: Path,
) -> None:
    analyzer, root = _analyzer(tmp_path)
    prefix = b"00:00.000001-1,EXCP,0,Descr=" + (b"x" * 14)
    assert len(prefix) == 48
    content = prefix + b"\r\n00:00.000002-1,QERR,0,Descr='real'\r\n"
    _write_log(root, "crlf-boundary.log", content)

    result = await analyzer.analyze(
        TechLogAnalysisRequest(
            SourcePath("crlf-boundary.log"),
            limits=TechLogLimits(max_record_bytes=48),
        ),
        OperationControls(timeout_seconds=5),
    )

    assert result.analysis is not None
    assert [event.event_name for event in result.analysis.events] == ["EXCP", "QERR"]
    assert result.analysis.events[0].parse_incomplete
