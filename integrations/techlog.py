from __future__ import annotations

import asyncio
import codecs
import hashlib
import os
import re
import stat
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from time import perf_counter

from tools.backends import BackendTrust, ToolBackendIdentity
from tools.onec import (
    DEFAULT_CONTROLS,
    Diagnostic,
    MutationState,
    OperationControls,
    OperationStatus,
    Retryability,
    SourcePath,
)
from tools.techlog import (
    TechLogAnalysis,
    TechLogAnalysisRequest,
    TechLogAnalysisResult,
    TechLogCategory,
    TechLogCorrelation,
    TechLogEvent,
    TechLogFailure,
    TechLogFailureKind,
    TechLogOperationName,
    TechLogSourceFile,
)

_PARSER_VERSION = "techlog-parser-v1"
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_HEADER = re.compile(
    r"^(?P<moment>[0-5]\d:[0-5]\d\.\d{6})-(?P<duration>\d{1,20}),"
    r"(?P<event>[A-Za-zА-Яа-яЁё0-9_.:-]{1,128}),(?P<level>\d{1,10})"
    r"(?:,(?P<fields>.*))?$"
)
_CORRELATION_KEYS = frozenset(
    {
        "t:clientid",
        "t:connectid",
        "t:transactionid",
        "session",
        "sessionid",
        "connection",
        "connectid",
        "transaction",
        "transactionid",
        "callid",
        "requestid",
        "contextid",
        "p:processname",
    }
)
_MESSAGE_KEYS = frozenset(
    {
        "descr",
        "description",
        "error",
        "exception",
        "message",
        "context",
        "excpcntx",
        "locks",
    }
)
_SQL_KEYS = frozenset({"sql", "sdbl", "query", "sqltext", "dbquery"})
_PROCESS_KEYS = ("process",)
_THREAD_KEYS = ("osthread", "thread", "t:threadid")
_PROCESS_VALUE = re.compile(r"[A-Za-z0-9_.-]{1,256}")
_THREAD_VALUE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_FIELD_KEY = re.compile(r"[A-Za-zА-Яа-яЁё0-9_.:-]{1,128}")
_KNOWN_KEYS = (
    _CORRELATION_KEYS
    | _MESSAGE_KEYS
    | _SQL_KEYS
    | frozenset(
        {
            *_PROCESS_KEYS,
            *_THREAD_KEYS,
            "usr",
            "user",
            "database",
            "dbms",
            "func",
            "cpu",
            "cputime",
            "memory",
            "memorypeak",
            "iname",
            "mname",
        }
    )
)


class _Abort(RuntimeError):
    def __init__(self, kind: TechLogFailureKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


class _StopAnalysis(Exception):
    pass


@dataclass(frozen=True, slots=True)
class RepositoryTechLogAnalyzerSettings:
    owned_root: Path
    allow_sensitive_text_excerpts: bool = False

    def __post_init__(self) -> None:
        absolute = Path(os.path.abspath(self.owned_root))
        resolved = Path(os.path.realpath(absolute))
        if not _same_path(absolute, resolved):
            raise ValueError("tech-log owned_root must not traverse links/reparse aliases")
        if resolved == Path(resolved.anchor) or not _real_directory(resolved):
            raise ValueError("tech-log owned_root must be a safe non-root directory")
        if not isinstance(self.allow_sensitive_text_excerpts, bool):
            raise TypeError("allow_sensitive_text_excerpts must be boolean")
        object.__setattr__(self, "owned_root", resolved)


@dataclass(slots=True)
class _Progress:
    bytes_scanned: int = 0
    records_scanned: int = 0
    malformed_records: int = 0
    correlations_ambiguous: int = 0
    correlations_incomplete: int = 0
    output_text_chars: int = 0


@dataclass(frozen=True, slots=True)
class _ParsedFields:
    values: dict[str, tuple[str, ...]]
    incomplete: bool
    field_limit_hit: bool


@dataclass(frozen=True, slots=True)
class _FileScan:
    source: TechLogSourceFile
    stop: bool
    valid_headers: int


class RepositoryTechnologicalLogAnalyzer:
    def __init__(
        self,
        settings: RepositoryTechLogAnalyzerSettings,
        *,
        clock: Callable[[], float] = perf_counter,
        utcnow: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._clock = clock
        self._utcnow = utcnow or (lambda: datetime.now(UTC))
        self._identity = ToolBackendIdentity(
            "repository-techlog",
            "Lesha-man/1c-ai-agent",
            _PARSER_VERSION,
            "integrations.techlog.RepositoryTechnologicalLogAnalyzer",
            BackendTrust.REPOSITORY,
        )

    @property
    def backend_identity(self) -> ToolBackendIdentity:
        return self._identity

    @property
    def parser_version(self) -> str:
        return _PARSER_VERSION

    async def analyze(
        self,
        request: TechLogAnalysisRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> TechLogAnalysisResult:
        started = self._clock()
        deadline = _deadline_monotonic(controls, started, self._utcnow())
        stop = threading.Event()
        worker = asyncio.create_task(
            asyncio.to_thread(self._analyze_sync, request, controls, stop, deadline)
        )
        try:
            analysis, diagnostics = await asyncio.shield(worker)
        except asyncio.CancelledError:
            stop.set()
            await asyncio.gather(asyncio.shield(worker), return_exceptions=True)
            raise
        except _Abort as exc:
            status = (
                OperationStatus.CANCELLED
                if exc.kind is TechLogFailureKind.CANCELLED
                else OperationStatus.FAILED
            )
            retryability = (
                Retryability.NEVER
                if exc.kind
                in {
                    TechLogFailureKind.INVALID_REQUEST,
                    TechLogFailureKind.SOURCE_VALIDATION,
                    TechLogFailureKind.FORMAT,
                    TechLogFailureKind.CANCELLED,
                }
                else Retryability.SAFE
            )
            return TechLogAnalysisResult(
                TechLogOperationName.ANALYZE,
                status,
                max(0.0, self._clock() - started),
                request,
                self.backend_identity,
                self.parser_version,
                failure=TechLogFailure(
                    exc.kind,
                    exc.message,
                    retryability,
                    MutationState.NOT_MUTATED,
                ),
            )
        except (OSError, OverflowError, TypeError, ValueError):
            return TechLogAnalysisResult(
                TechLogOperationName.ANALYZE,
                OperationStatus.FAILED,
                max(0.0, self._clock() - started),
                request,
                self.backend_identity,
                self.parser_version,
                failure=TechLogFailure(
                    TechLogFailureKind.INTERNAL,
                    "repository technological-log analyzer failed internally",
                    Retryability.SAFE,
                    MutationState.NOT_MUTATED,
                ),
            )
        return TechLogAnalysisResult(
            TechLogOperationName.ANALYZE,
            OperationStatus.SUCCEEDED,
            max(0.0, self._clock() - started),
            request,
            self.backend_identity,
            self.parser_version,
            analysis=analysis,
            diagnostics=diagnostics,
        )

    def _analyze_sync(
        self,
        request: TechLogAnalysisRequest,
        controls: OperationControls,
        stop: threading.Event,
        deadline: float | None,
    ) -> tuple[TechLogAnalysis, tuple[Diagnostic, ...]]:
        if not isinstance(request, TechLogAnalysisRequest):
            raise _Abort(TechLogFailureKind.INVALID_REQUEST, "tech-log request is invalid")
        self._check_abort(controls, stop, deadline)
        files = self._resolve_files(request, controls, stop, deadline)
        progress = _Progress()
        events: list[TechLogEvent] = []
        source_files: list[TechLogSourceFile] = []
        truncation: list[str] = []
        diagnostics: list[Diagnostic] = []
        selected = files
        if len(files) > request.limits.max_files:
            selected = files[: request.limits.max_files]
            truncation.append("file_limit")
        valid_headers = 0
        for path in selected:
            self._check_abort(controls, stop, deadline)
            scan = self._scan_file(
                path,
                request,
                controls,
                stop,
                deadline,
                progress,
                events,
                truncation,
            )
            source_files.append(scan.source)
            valid_headers += scan.valid_headers
            if scan.stop:
                break
        if valid_headers == 0:
            raise _Abort(
                TechLogFailureKind.FORMAT,
                "selected technological-log source contains no supported event records",
            )
        if progress.malformed_records:
            diagnostics.append(
                Diagnostic.bounded(
                    "techlog.malformed-records",
                    f"malformed or incomplete records={progress.malformed_records}",
                )
            )
        if truncation:
            diagnostics.append(
                Diagnostic.bounded(
                    "techlog.truncated",
                    "analysis stopped at repository bounds: " + ",".join(dict.fromkeys(truncation)),
                )
            )
        reasons = tuple(dict.fromkeys(truncation))
        return (
            TechLogAnalysis(
                request.source,
                len(files),
                tuple(source_files),
                tuple(events),
                progress.bytes_scanned,
                progress.records_scanned,
                progress.malformed_records,
                progress.correlations_ambiguous,
                progress.correlations_incomplete,
                bool(reasons),
                reasons,
            ),
            tuple(diagnostics),
        )

    def _resolve_files(
        self,
        request: TechLogAnalysisRequest,
        controls: OperationControls,
        stop: threading.Event,
        deadline: float | None,
    ) -> tuple[Path, ...]:
        root = self._settings.owned_root
        relative_parts = PurePosixPath(request.source.value).parts
        candidate = root.joinpath(*relative_parts)
        absolute = Path(os.path.abspath(candidate))
        resolved = Path(os.path.realpath(absolute))
        if (
            not _under_root(root, resolved)
            or not _same_path(absolute, resolved)
            or not _under_root(root, absolute)
        ):
            raise _Abort(
                TechLogFailureKind.SOURCE_VALIDATION,
                "tech-log source escapes owned root or traverses a link/reparse alias",
            )
        try:
            info = resolved.lstat()
        except OSError as exc:
            raise _Abort(
                TechLogFailureKind.SOURCE_VALIDATION,
                "tech-log source is unavailable",
            ) from exc
        if _link_like(info):
            raise _Abort(
                TechLogFailureKind.SOURCE_VALIDATION,
                "tech-log source must not be a link/reparse point",
            )
        if stat.S_ISREG(info.st_mode):
            if resolved.suffix.casefold() != ".log":
                raise _Abort(
                    TechLogFailureKind.SOURCE_VALIDATION,
                    "selected technological-log file must use .log",
                )
            return (resolved,)
        if not stat.S_ISDIR(info.st_mode):
            raise _Abort(
                TechLogFailureKind.SOURCE_VALIDATION,
                "tech-log source must be a regular .log file or real directory",
            )
        entries_seen = 0
        result: list[Path] = []
        pending = [resolved]
        while pending:
            self._check_abort(controls, stop, deadline)
            directory = pending.pop()
            try:
                with os.scandir(directory) as iterator:
                    entries: list[os.DirEntry[str]] = []
                    for entry in iterator:
                        self._check_abort(controls, stop, deadline)
                        entries_seen += 1
                        if entries_seen > request.limits.max_directory_entries:
                            raise _Abort(
                                TechLogFailureKind.SOURCE_VALIDATION,
                                "tech-log source exceeds directory-entry validation bound",
                            )
                        entries.append(entry)
                    entries.sort(key=lambda item: item.name.casefold())
                    for entry in entries:
                        self._check_abort(controls, stop, deadline)
                        try:
                            entry_info = entry.stat(follow_symlinks=False)
                        except OSError as exc:
                            raise _Abort(
                                TechLogFailureKind.SOURCE_VALIDATION,
                                "tech-log source entry cannot be inspected",
                            ) from exc
                        path = Path(entry.path)
                        if _link_like(entry_info):
                            raise _Abort(
                                TechLogFailureKind.SOURCE_VALIDATION,
                                "tech-log source tree contains a link/reparse point",
                            )
                        if stat.S_ISDIR(entry_info.st_mode):
                            pending.append(path)
                        elif stat.S_ISREG(entry_info.st_mode):
                            if getattr(entry_info, "st_nlink", 1) > 1:
                                raise _Abort(
                                    TechLogFailureKind.SOURCE_VALIDATION,
                                    "tech-log source tree contains a hard-linked file",
                                )
                            if path.suffix.casefold() == ".log":
                                result.append(path)
                        else:
                            raise _Abort(
                                TechLogFailureKind.SOURCE_VALIDATION,
                                "tech-log source tree contains a non-file entry",
                            )
            except OSError as exc:
                raise _Abort(
                    TechLogFailureKind.SOURCE_VALIDATION,
                    "tech-log directory cannot be enumerated safely",
                ) from exc
        if not result:
            raise _Abort(
                TechLogFailureKind.SOURCE_VALIDATION,
                "tech-log source contains no .log files",
            )
        return tuple(
            sorted(
                result,
                key=lambda item: (
                    _portable_relative(root, item).value.casefold(),
                    _portable_relative(root, item).value,
                ),
            )
        )

    def _scan_file(
        self,
        path: Path,
        request: TechLogAnalysisRequest,
        controls: OperationControls,
        stop: threading.Event,
        deadline: float | None,
        progress: _Progress,
        events: list[TechLogEvent],
        truncation: list[str],
    ) -> _FileScan:
        root = self._settings.owned_root
        relative = _portable_relative(root, path)
        absolute = Path(os.path.abspath(path))
        resolved = Path(os.path.realpath(absolute))
        if not _same_path(absolute, resolved) or not _under_root(root, resolved):
            raise _Abort(
                TechLogFailureKind.SOURCE_VALIDATION,
                "tech-log file changed into a link/reparse alias before analysis",
            )
        try:
            before = path.lstat()
        except OSError as exc:
            raise _Abort(
                TechLogFailureKind.SOURCE_VALIDATION,
                "tech-log file became unavailable before analysis",
            ) from exc
        if (
            _link_like(before)
            or not stat.S_ISREG(before.st_mode)
            or getattr(before, "st_nlink", 1) > 1
        ):
            raise _Abort(
                TechLogFailureKind.SOURCE_VALIDATION,
                "tech-log source changed type or hard-link identity before analysis",
            )
        descriptor = _open_readonly_descriptor(path, before)
        digest = hashlib.sha256()
        scanned = 0
        stop_analysis = False
        valid_headers = 0
        record_lines: list[str] = []
        record_bytes = 0
        record_incomplete = False
        record_quote: str | None = None
        physical_continuation = False
        header: re.Match[str] | None = None
        decoder = codecs.getincrementaldecoder("utf-8-sig")("strict")

        def flush() -> None:
            nonlocal valid_headers
            nonlocal record_lines
            nonlocal record_bytes
            nonlocal record_incomplete
            nonlocal record_quote
            nonlocal header
            if header is None:
                return
            if progress.records_scanned >= request.limits.max_records:
                truncation.append("record_limit")
                raise _StopAnalysis
            progress.records_scanned += 1
            valid_headers += 1
            tail = header.group("fields") or ""
            if len(record_lines) > 1:
                continuation = "\n".join(record_lines[1:])
                tail = f"{tail}\n{continuation}" if tail else continuation
            event = self._normalize_event(
                relative,
                progress.records_scanned,
                header,
                tail,
                request,
                progress,
                record_incomplete,
                truncation,
            )
            if event is not None:
                if len(events) >= request.limits.max_events:
                    truncation.append("event_limit")
                    raise _StopAnalysis
                events.append(event)
            record_lines = []
            record_bytes = 0
            record_incomplete = False
            record_quote = None
            header = None

        try:
            with os.fdopen(descriptor, "rb", closefd=True) as stream:
                descriptor = -1
                try:
                    while True:
                        self._check_abort(controls, stop, deadline)
                        remaining = request.limits.max_bytes - progress.bytes_scanned
                        if remaining <= 0:
                            if stream.tell() < before.st_size:
                                truncation.append("byte_limit")
                                if header is not None:
                                    record_incomplete = True
                                stop_analysis = True
                            break
                        raw = stream.readline(min(request.limits.max_record_bytes + 1, remaining))
                        if not raw:
                            break
                        digest.update(raw)
                        scanned += len(raw)
                        progress.bytes_scanned += len(raw)
                        try:
                            line = decoder.decode(raw, final=False).rstrip("\r\n")
                        except UnicodeDecodeError as exc:
                            raise _Abort(
                                TechLogFailureKind.FORMAT,
                                "technological-log input is not valid UTF-8",
                            ) from exc
                        candidate = (
                            None
                            if physical_continuation or record_quote is not None
                            else _HEADER.match(line)
                        )
                        if candidate is not None:
                            flush()
                            header = candidate
                            record_lines = [line]
                            record_bytes = len(raw)
                            record_incomplete = record_bytes > request.limits.max_record_bytes
                            record_quote = _advance_quote_state(line, None)
                            if record_incomplete:
                                truncation.append("record_size_limit")
                        elif header is None:
                            if line.strip():
                                progress.malformed_records += 1
                        else:
                            next_record_bytes = record_bytes + len(raw)
                            if (
                                not record_incomplete
                                and next_record_bytes <= request.limits.max_record_bytes
                            ):
                                record_lines.append(line)
                            if next_record_bytes > request.limits.max_record_bytes:
                                record_incomplete = True
                                truncation.append("record_size_limit")
                            record_bytes = next_record_bytes
                            record_quote = _advance_quote_state(line, record_quote)
                        physical_continuation = not raw.endswith(b"\n")
                        if (
                            progress.bytes_scanned >= request.limits.max_bytes
                            and stream.tell() < before.st_size
                        ):
                            truncation.append("byte_limit")
                            if header is not None:
                                record_incomplete = True
                            stop_analysis = True
                            break
                    if not stop_analysis:
                        try:
                            decoder.decode(b"", final=True)
                        except UnicodeDecodeError as exc:
                            raise _Abort(
                                TechLogFailureKind.FORMAT,
                                "technological-log input ends with invalid UTF-8",
                            ) from exc
                    if header is not None:
                        flush()
                except _StopAnalysis:
                    stop_analysis = True
                file_bytes_complete = stream.tell() >= before.st_size
        except OSError as exc:
            raise _Abort(
                TechLogFailureKind.SOURCE_VALIDATION,
                "tech-log file cannot be read",
            ) from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        try:
            after = path.lstat()
        except OSError as exc:
            raise _Abort(
                TechLogFailureKind.SOURCE_VALIDATION,
                "tech-log file disappeared during analysis",
            ) from exc
        if (
            _link_like(after)
            or not stat.S_ISREG(after.st_mode)
            or getattr(after, "st_nlink", 1) > 1
            or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or after.st_size < scanned
        ):
            raise _Abort(
                TechLogFailureKind.SOURCE_VALIDATION,
                "tech-log file changed while it was being analyzed",
            )
        complete = file_bytes_complete and scanned == before.st_size
        source = TechLogSourceFile(
            relative,
            before.st_size,
            scanned,
            digest.hexdigest(),
            digest.hexdigest() if complete else None,
            complete,
        )
        return _FileScan(source, stop_analysis, valid_headers)

    def _normalize_event(
        self,
        source: SourcePath,
        record_index: int,
        header: re.Match[str],
        tail: str,
        request: TechLogAnalysisRequest,
        progress: _Progress,
        record_incomplete: bool,
        truncation: list[str],
    ) -> TechLogEvent | None:
        parsed = _parse_fields(tail, request.limits.max_fields_per_record)
        parse_incomplete = record_incomplete or parsed.incomplete
        if parse_incomplete:
            progress.malformed_records += 1
        if parsed.field_limit_hit:
            truncation.append("field_limit")
        event_name = header.group("event").upper()
        duration_us = int(header.group("duration"))
        duration_ms = duration_us / 1000.0
        categories = _classify(event_name, duration_ms, parsed.values, request)
        if request.filter.event_names and event_name not in request.filter.event_names:
            return None
        if not any(item in request.filter.categories for item in categories):
            return None

        correlations, ambiguous, correlations_truncated = _correlations(
            parsed.values,
            request.limits.max_correlations_per_event,
        )
        incomplete = not correlations
        if ambiguous:
            progress.correlations_ambiguous += 1
        if correlations_truncated:
            truncation.append("correlation_limit")
        if incomplete:
            progress.correlations_incomplete += 1
        message_values = _field_values(parsed.values, _MESSAGE_KEYS)
        sql_values = _field_values(parsed.values, _SQL_KEYS)
        unknown = tuple(sorted(key for key in parsed.values if key not in _KNOWN_KEYS))
        unknown_truncated = len(unknown) > request.limits.max_unknown_fields_per_event
        if unknown_truncated:
            truncation.append("unknown_field_limit")
        unknown = unknown[: request.limits.max_unknown_fields_per_event]
        return TechLogEvent(
            source=source,
            record_index=record_index,
            moment=header.group("moment"),
            duration_us=duration_us,
            duration_ms=duration_ms,
            event_name=event_name,
            level=int(header.group("level")),
            categories=categories,
            process=_safe_first_field(parsed.values, _PROCESS_KEYS, _PROCESS_VALUE),
            os_thread=_safe_first_field(parsed.values, _THREAD_KEYS, _THREAD_VALUE),
            correlations=correlations,
            correlation_ambiguous=ambiguous,
            correlations_truncated=correlations_truncated,
            correlation_incomplete=incomplete,
            parse_incomplete=parse_incomplete,
            message_sha256=_hash_values(message_values),
            message_excerpt=self._sensitive_excerpt(
                message_values,
                request,
                progress,
                truncation,
            ),
            sql_sha256=_hash_values(sql_values),
            sql_excerpt=self._sensitive_excerpt(
                sql_values,
                request,
                progress,
                truncation,
            ),
            unknown_fields=unknown,
            unknown_fields_truncated=unknown_truncated,
        )

    def _sensitive_excerpt(
        self,
        values: tuple[str, ...],
        request: TechLogAnalysisRequest,
        progress: _Progress,
        truncation: list[str],
    ) -> str | None:
        if not values or not self._settings.allow_sensitive_text_excerpts:
            return None
        joined = " | ".join(value.strip() for value in values if value.strip())
        if not joined:
            return None
        remaining = request.limits.max_output_text_chars - progress.output_text_chars
        if remaining <= 0:
            truncation.append("output_text_limit")
            return None
        excerpt = joined[: min(4096, remaining)]
        progress.output_text_chars += len(excerpt)
        if len(excerpt) < len(joined):
            truncation.append("output_text_limit")
        return excerpt

    def _check_abort(
        self,
        controls: OperationControls,
        stop: threading.Event,
        deadline: float | None,
    ) -> None:
        if stop.is_set() or (
            controls.cancellation is not None and controls.cancellation.is_cancelled
        ):
            raise _Abort(
                TechLogFailureKind.CANCELLED,
                "technological-log analysis was cancelled",
            )
        if deadline is not None and self._clock() >= deadline:
            raise _Abort(
                TechLogFailureKind.TIMEOUT,
                "technological-log analysis timed out",
            )


def _open_readonly_descriptor(path: Path, expected: os.stat_result) -> int:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise _Abort(
            TechLogFailureKind.SOURCE_VALIDATION,
            "tech-log file cannot be opened without following links",
        ) from exc
    try:
        opened = os.fstat(descriptor)
    except OSError as exc:
        os.close(descriptor)
        raise _Abort(
            TechLogFailureKind.SOURCE_VALIDATION,
            "tech-log file identity cannot be verified after opening",
        ) from exc
    if (
        not stat.S_ISREG(opened.st_mode)
        or getattr(opened, "st_nlink", 1) > 1
        or (opened.st_dev, opened.st_ino) != (expected.st_dev, expected.st_ino)
    ):
        os.close(descriptor)
        raise _Abort(
            TechLogFailureKind.SOURCE_VALIDATION,
            "tech-log file identity changed while opening",
        )
    return descriptor


def _deadline_monotonic(
    controls: OperationControls,
    started: float,
    now: datetime,
) -> float | None:
    candidates: list[float] = []
    if controls.timeout_seconds is not None:
        candidates.append(started + controls.timeout_seconds)
    if controls.deadline is not None:
        remaining = (controls.deadline - now).total_seconds()
        candidates.append(started + max(0.0, remaining))
    return min(candidates) if candidates else None


def _parse_fields(text: str, max_fields: int) -> _ParsedFields:
    tokens, incomplete, field_limit_hit = _split_csv(text, max_fields)
    incomplete = incomplete or field_limit_hit
    values: dict[str, list[str]] = {}
    for token in tokens:
        if "=" not in token:
            if token.strip():
                incomplete = True
            continue
        raw_key, raw_value = token.split("=", 1)
        key = raw_key.strip().casefold()
        if _FIELD_KEY.fullmatch(key) is None:
            incomplete = True
            continue
        values.setdefault(key, []).append(_unquote(raw_value.strip()))
    return _ParsedFields(
        {key: tuple(items) for key, items in values.items()},
        incomplete,
        field_limit_hit,
    )


def _split_csv(text: str, max_fields: int) -> tuple[tuple[str, ...], bool, bool]:
    if not text:
        return (), False, False
    result: list[str] = []
    buffer: list[str] = []
    quote: str | None = None
    field_index = 0
    field_limit_hit = False
    index = 0
    while index < len(text):
        char = text[index]
        retain = field_index < max_fields
        if quote is None:
            if char in {"'", '"'}:
                quote = char
                if retain:
                    buffer.append(char)
            elif char == ",":
                if retain:
                    result.append("".join(buffer))
                field_index += 1
                field_limit_hit = field_limit_hit or field_index >= max_fields
                buffer = []
            elif retain:
                buffer.append(char)
        else:
            if retain:
                buffer.append(char)
            if char == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    if retain:
                        buffer.append(text[index + 1])
                    index += 1
                else:
                    quote = None
        index += 1
    if field_index < max_fields:
        result.append("".join(buffer))
    return tuple(result), quote is not None, field_limit_hit


def _advance_quote_state(text: str, quote: str | None) -> str | None:
    index = 0
    while index < len(text):
        char = text[index]
        if quote is None:
            if char in {"'", '"'}:
                quote = char
        elif char == quote:
            if index + 1 < len(text) and text[index + 1] == quote:
                index += 1
            else:
                quote = None
        index += 1
    return quote


def _portable_relative(root: Path, path: Path) -> SourcePath:
    try:
        return SourcePath(path.relative_to(root).as_posix())
    except ValueError as exc:
        raise _Abort(
            TechLogFailureKind.SOURCE_VALIDATION,
            "tech-log source contains a non-portable relative path",
        ) from exc


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        quote = value[0]
        return value[1:-1].replace(quote * 2, quote)
    return value


def _classify(
    event_name: str,
    duration_ms: float,
    fields: dict[str, tuple[str, ...]],
    request: TechLogAnalysisRequest,
) -> tuple[TechLogCategory, ...]:
    categories: list[TechLogCategory] = []
    if event_name in {"EXCP", "EXCPCNTX", "QERR", "ERROR", "EXCEPTION"} or (
        set(fields) & {"error", "exception"}
    ):
        categories.append(TechLogCategory.ERROR)
    if "DEADLOCK" in event_name:
        categories.append(TechLogCategory.DEADLOCK)
    if event_name in {"TLOCK", "LOCK"} or ("LOCK" in event_name and "DEADLOCK" not in event_name):
        categories.append(TechLogCategory.LOCK)
    if "WAIT" in event_name or event_name == "TTIMEOUT":
        categories.append(TechLogCategory.WAIT)
    if (
        event_name == "SDBL"
        or event_name.startswith("DBMS")
        or event_name in {"DBPOSTGRS", "DBORACLE", "DB2"}
        or bool(set(fields) & _SQL_KEYS)
    ):
        categories.append(TechLogCategory.DATABASE)
    if event_name in {"CALL", "SCALL", "VCALL"} or event_name.endswith("CALL"):
        categories.append(TechLogCategory.CALL)
    if duration_ms >= request.filter.slow_threshold_ms:
        categories.append(TechLogCategory.SLOW)
    if not categories:
        categories.append(TechLogCategory.OTHER)
    return tuple(dict.fromkeys(categories))


def _correlations(
    fields: dict[str, tuple[str, ...]],
    maximum: int,
) -> tuple[tuple[TechLogCorrelation, ...], bool, bool]:
    result: list[TechLogCorrelation] = []
    ambiguous = False
    truncated = False
    for key in sorted(set(fields) & _CORRELATION_KEYS):
        values = tuple(value for value in fields[key] if value)
        digests = tuple(dict.fromkeys(_hash_text(value) for value in values))
        if len(digests) > 1:
            ambiguous = True
        if digests and len(result) < maximum:
            result.append(TechLogCorrelation(key, digests[0]))
        elif digests:
            truncated = True
    return tuple(result), ambiguous, truncated


def _field_values(
    fields: dict[str, tuple[str, ...]],
    keys: frozenset[str],
) -> tuple[str, ...]:
    result: list[str] = []
    for key in sorted(set(fields) & keys):
        result.extend(value for value in fields[key] if value)
    return tuple(result)


def _safe_first_field(
    fields: dict[str, tuple[str, ...]],
    keys: tuple[str, ...],
    pattern: re.Pattern[str],
) -> str | None:
    for key in keys:
        values = fields.get(key)
        if values:
            value = values[0].strip()
            if pattern.fullmatch(value) is not None:
                return value
    return None


def _hash_values(values: tuple[str, ...]) -> str | None:
    if not values:
        return None
    digest = hashlib.sha256()
    for value in values:
        digest.update(value.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def _hash_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _under_root(root: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(str(left)) == os.path.normcase(str(right))


def _link_like(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    )


def _real_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not _link_like(info)


__all__ = [
    "RepositoryTechLogAnalyzerSettings",
    "RepositoryTechnologicalLogAnalyzer",
]
