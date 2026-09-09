from __future__ import annotations

import asyncio
import os
import re
import stat
import tempfile
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from itertools import islice
from pathlib import Path
from threading import Event
from time import monotonic

from tools.onec import OperationControls, SearchMatch, SourcePath

from .._workspace_change_token import file_change_token
from . import source_search_index as source_index_module
from .source_search_index import (
    PersistentSourceSearchIndex,
    SourceIndexRefresh,
    SourceIndexSearch,
    SourceSearchIndexCancelled,
    SourceSearchIndexError,
)
from .transport import (
    McpServerSpec,
    McpTransport,
    McpTransportError,
    NativeReply,
    NativeServer,
    NativeTool,
    TransportFailureKind,
)

_INDEXED_GLOB = "*.{bsl,xml,mdo}"
_MAX_TOP_LEVEL_UNBOUNDED_REPEATS = 8
_COLD_LIVE_SCAN_FILE_THRESHOLD = 2048
_COLD_LIVE_SCAN_PROBE_SECONDS = 1.0
_COLD_LIVE_SCAN_WORKERS = 8
_COLD_LIVE_SCAN_BATCH_FILES = 64
_READY_MARKER_VERSION = 1
_ASCII_IGNORECASE_EXTRA_FOLDS = {
    "i": ("İ", "ı"),
    "k": ("K",),
    "s": ("ſ",),
}


def _literal_bytes_expression(
    pattern: str,
    *,
    case_insensitive: bool,
) -> re.Pattern[bytes] | None:
    """Build an exact UTF-8 prefilter for ASCII literal regex semantics.

    Python Unicode ``re.IGNORECASE`` lets ASCII ``i``, ``k`` and ``s`` match four
    additional non-ASCII code points. Include those UTF-8 spellings so the binary
    prefilter cannot discard a file that the authoritative text regex would match.
    Non-ASCII queries stay on the text path because their full Unicode case mapping is
    intentionally owned by Python's regex engine.
    """

    if not pattern.isascii():
        return None
    if not case_insensitive:
        return re.compile(re.escape(pattern.encode("ascii")))

    pieces: list[bytes] = []
    for char in pattern:
        if not ("A" <= char <= "Z" or "a" <= char <= "z"):
            pieces.append(re.escape(char.encode("ascii")))
            continue
        folded = char.casefold()
        lower = folded.encode("ascii")
        upper = folded.upper().encode("ascii")
        extras = _ASCII_IGNORECASE_EXTRA_FOLDS.get(folded)
        if extras is None:
            pieces.append(b"[" + lower + upper + b"]")
            continue
        variants = [lower, upper]
        variants.extend(item.encode("utf-8") for item in extras)
        pieces.append(b"(?:" + b"|".join(re.escape(item) for item in variants) + b")")
    return re.compile(b"".join(pieces))


class _FastInitialSourceSearchIndex(PersistentSourceSearchIndex):
    """Avoid a full cold SQLite/FTS build before the first useful literal search.

    Small source trees keep the normal persistent-index behavior. Large or slow cold
    trees use a bounded deterministic live scan for literal searches until a complete
    persistent cache already exists. This avoids making the first product search pay for
    reading every source file while preserving the existing SQLite/FTS path for warm
    caches.

    A fresh/reopened persistent index also has no in-process ChangeTime observation to
    compare against, so matching size/mtime remains sufficient for reuse. After an
    explicit product invalidation we restore native ChangeTime tokens before refresh.
    """

    def __init__(self, source_root: Path, cache_root: Path, source_revision: str) -> None:
        self._native_change_tokens_required = False
        super().__init__(source_root, cache_root, source_revision)
        self._ready_path = self.path.with_name(f"{self.path.name}.ready")

    def invalidate(self) -> None:
        self._native_change_tokens_required = True
        super().invalidate()

    def refresh(self, *, cancelled: Callable[[], bool] | None = None) -> SourceIndexRefresh:
        result = super().refresh(cancelled=cancelled)
        self._native_change_tokens_required = False
        self._write_ready_marker()
        return result

    def cold_live_scan_required(
        self,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        """Return whether a cold tree should defer the full persistent build."""

        stop = cancelled or (lambda: False)
        if stop():
            raise SourceSearchIndexCancelled
        if self._persistent_cache_ready():
            return False
        return self._source_file_count_at_least(
            _COLD_LIVE_SCAN_FILE_THRESHOLD,
            cancelled=stop,
        )

    def search(
        self,
        pattern: str,
        *,
        max_results: int,
        case_insensitive: bool,
        cancelled: Callable[[], bool] | None = None,
    ) -> SourceIndexSearch:
        if not source_index_module._literal_pattern(pattern):
            return super().search(
                pattern,
                max_results=max_results,
                case_insensitive=case_insensitive,
                cancelled=cancelled,
            )
        if max_results < 1:
            raise ValueError("source search result limit must be positive")
        if len(pattern) > source_index_module._MAX_REGEX_PATTERN_CHARS:
            raise SourceSearchIndexError(
                "unsafe source search regex is not allowed",
                invalid_pattern=True,
            )

        stop = cancelled or (lambda: False)
        if not self.cold_live_scan_required(cancelled=stop):
            return super().search(
                pattern,
                max_results=max_results,
                case_insensitive=case_insensitive,
                cancelled=stop,
            )

        while not self._search_lock.acquire(timeout=source_index_module._SEARCH_LOCK_POLL_SECONDS):
            if stop():
                raise SourceSearchIndexCancelled
        try:
            while True:
                if stop():
                    raise SourceSearchIndexCancelled
                with self._generation_lock:
                    generation = self._generation
                result = self._live_literal_search(
                    pattern,
                    max_results=max_results,
                    case_insensitive=case_insensitive,
                    cancelled=stop,
                )
                with self._generation_lock:
                    if self._generation == generation:
                        return result
                    # A product mutation completed during the live scan. Restart from
                    # the new authoritative generation instead of returning mixed data.
        finally:
            self._search_lock.release()

    def _persistent_cache_ready(self) -> bool:
        """Use an explicit completion marker; never inspect SQLite on the fast path.

        Cold refresh is one transaction. The marker is written only after that
        transaction commits, so a missing marker means the cache is merely a derived,
        incomplete performance artifact and must not delay authoritative live search.
        """

        if self.path.is_symlink() or self._ready_path.is_symlink():
            raise SourceSearchIndexError("source search index cache path is unsafe")
        if not self.path.exists() or not self._ready_path.exists():
            return False
        if not self.path.is_file() or not self._ready_path.is_file():
            raise SourceSearchIndexError("source search index cache path is invalid")
        try:
            marker_info = self._ready_path.lstat()
            if source_index_module._link_like(marker_info):
                raise SourceSearchIndexError("source search index cache path is unsafe")
            marker = self._ready_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SourceSearchIndexError(
                "persistent source search cache cannot be inspected"
            ) from exc
        expected = f"{_READY_MARKER_VERSION}\n{self.source_revision}\n"
        return marker == expected

    def _write_ready_marker(self) -> None:
        payload = f"{_READY_MARKER_VERSION}\n{self.source_revision}\n"
        temporary: Path | None = None
        try:
            self.cache_root.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.cache_root,
                prefix=f"{self._ready_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as stream:
                stream.write(payload)
                temporary = Path(stream.name)
            os.replace(temporary, self._ready_path)
            temporary = None
        except OSError:
            # The marker is a reuse hint only. A committed SQLite cache remains valid
            # for this process even if reopening it later falls back to live scanning.
            return
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink()

    def _source_file_count_at_least(
        self,
        minimum: int,
        *,
        cancelled: Callable[[], bool],
    ) -> bool:
        started = monotonic()
        probe_expired = False

        def probe_cancelled() -> bool:
            nonlocal probe_expired
            if cancelled():
                return True
            probe_expired = monotonic() - started >= _COLD_LIVE_SCAN_PROBE_SECONDS
            return probe_expired

        try:
            for count, _entry in enumerate(
                self._iter_live_source_files(probe_cancelled),
                start=1,
            ):
                if count >= minimum:
                    return True
        except SourceSearchIndexCancelled:
            if cancelled():
                raise
            if probe_expired:
                return True
            raise
        return False

    def _live_literal_search(
        self,
        pattern: str,
        *,
        max_results: int,
        case_insensitive: bool,
        cancelled: Callable[[], bool],
    ) -> SourceIndexSearch:
        flags = re.IGNORECASE if case_insensitive else 0
        expression = re.compile(pattern, flags)
        bytes_expression = _literal_bytes_expression(
            pattern,
            case_insensitive=case_insensitive,
        )
        matches: list[SearchMatch] = []
        files_scanned = 0
        bytes_read = 0
        files = self._iter_live_source_files(cancelled)

        with ThreadPoolExecutor(max_workers=_COLD_LIVE_SCAN_WORKERS) as executor:
            while True:
                if cancelled():
                    raise SourceSearchIndexCancelled
                batch = tuple(islice(files, _COLD_LIVE_SCAN_BATCH_FILES))
                if not batch:
                    break
                futures: list[Future[tuple[SearchMatch, ...]]] = [
                    executor.submit(
                        self._scan_live_literal_file,
                        path,
                        expression,
                        bytes_expression,
                        cancelled,
                    )
                    for path, _info in batch
                ]
                try:
                    batch_matches = tuple(future.result() for future in futures)
                except BaseException:
                    for future in futures:
                        future.cancel()
                    raise

                files_scanned += len(batch)
                bytes_read += sum(int(info.st_size) for _path, info in batch)
                for file_matches in batch_matches:
                    for match in file_matches:
                        matches.append(match)
                        if len(matches) >= max_results:
                            return SourceIndexSearch(
                                tuple(matches),
                                SourceIndexRefresh(
                                    files_scanned,
                                    0,
                                    0,
                                    0,
                                    0,
                                    bytes_read,
                                    performed=False,
                                ),
                                False,
                            )

        return SourceIndexSearch(
            tuple(matches),
            SourceIndexRefresh(
                files_scanned,
                0,
                0,
                0,
                0,
                bytes_read,
                performed=False,
            ),
            False,
        )

    def _scan_live_literal_file(
        self,
        path: Path,
        expression: re.Pattern[str],
        bytes_expression: re.Pattern[bytes] | None,
        cancelled: Callable[[], bool],
    ) -> tuple[SearchMatch, ...]:
        if cancelled():
            raise SourceSearchIndexCancelled
        try:
            if bytes_expression is None:
                text = path.read_text(encoding="utf-8", errors="replace")
            else:
                data = path.read_bytes()
                if cancelled():
                    raise SourceSearchIndexCancelled
                if bytes_expression.search(data) is None:
                    return ()
                text = data.decode("utf-8", errors="replace")
        except OSError as exc:
            raise SourceSearchIndexError("source search index file cannot be read") from exc
        if cancelled():
            raise SourceSearchIndexCancelled
        if expression.search(text) is None:
            return ()

        relative = path.relative_to(self.source_root).as_posix()
        matches: list[SearchMatch] = []
        for line_number, line in enumerate(text.splitlines(), start=1):
            if cancelled():
                raise SourceSearchIndexCancelled
            if expression.search(line):
                matches.append(SearchMatch(SourcePath(relative), line[:400], line_number))
        return tuple(matches)

    def _iter_live_source_files(
        self,
        cancelled: Callable[[], bool],
    ) -> Iterator[tuple[Path, os.stat_result]]:
        yield from self._walk_live_directory(self.source_root, cancelled)

    def _walk_live_directory(
        self,
        directory: Path,
        cancelled: Callable[[], bool],
    ) -> Iterator[tuple[Path, os.stat_result]]:
        if cancelled():
            raise SourceSearchIndexCancelled
        try:
            directory_info = directory.lstat()
            entries = sorted(
                os.scandir(directory),
                key=lambda item: (item.name.casefold(), item.name),
            )
        except OSError as exc:
            raise SourceSearchIndexError("source search index traversal failed") from exc
        if source_index_module._link_like(directory_info) or not stat.S_ISDIR(
            directory_info.st_mode
        ):
            raise SourceSearchIndexError("source search index contains unsafe directory")

        for entry in entries:
            if cancelled():
                raise SourceSearchIndexCancelled
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise SourceSearchIndexError(
                    "source search index entry cannot be inspected"
                ) from exc
            if source_index_module._link_like(info):
                raise SourceSearchIndexError("source search index contains link/reparse entry")
            path = Path(entry.path)
            if stat.S_ISDIR(info.st_mode):
                yield from self._walk_live_directory(path, cancelled)
                continue
            if not stat.S_ISREG(info.st_mode):
                raise SourceSearchIndexError("source search index contains non-file entry")
            if path.suffix.casefold() in source_index_module._SEARCH_SUFFIXES:
                yield path, info

    def _scan_shape(
        self,
        cancelled: Callable[[], bool],
    ) -> tuple[source_index_module._ShapeFile, ...]:
        result: list[source_index_module._ShapeFile] = []
        stack = [self.source_root]
        while stack:
            if cancelled():
                raise SourceSearchIndexCancelled
            directory = stack.pop()
            try:
                directory_info = directory.lstat()
                entries = sorted(os.scandir(directory), key=lambda item: item.name.casefold())
            except OSError as exc:
                raise SourceSearchIndexError("source search index traversal failed") from exc
            if source_index_module._link_like(directory_info) or not stat.S_ISDIR(
                directory_info.st_mode
            ):
                raise SourceSearchIndexError("source search index contains unsafe directory")
            child_directories: list[Path] = []
            for entry in entries:
                if cancelled():
                    raise SourceSearchIndexCancelled
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise SourceSearchIndexError(
                        "source search index entry cannot be inspected"
                    ) from exc
                if source_index_module._link_like(info):
                    raise SourceSearchIndexError("source search index contains link/reparse entry")
                path = Path(entry.path)
                if stat.S_ISDIR(info.st_mode):
                    child_directories.append(path)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise SourceSearchIndexError("source search index contains non-file entry")
                if path.suffix.casefold() not in source_index_module._SEARCH_SUFFIXES:
                    continue
                try:
                    change_token = (
                        file_change_token(path, info) if self._native_change_tokens_required else 0
                    )
                except OSError as exc:
                    raise SourceSearchIndexError(
                        "source search index entry change generation cannot be inspected"
                    ) from exc
                result.append(
                    source_index_module._ShapeFile(
                        path=path,
                        relative=path.relative_to(self.source_root).as_posix(),
                        size=int(info.st_size),
                        mtime_ns=int(info.st_mtime_ns),
                        change_token=change_token,
                    )
                )
            stack.extend(reversed(child_directories))
        result.sort(key=lambda item: (item.relative.casefold(), item.relative))
        return tuple(result)


class IndexedSourceMcpTransport:
    """Preserve the audited MCP transport contract while accelerating files_search."""

    def __init__(
        self,
        delegate: McpTransport,
        *,
        source_root: Path,
        cache_root: Path,
        source_revision: str,
    ) -> None:
        self._delegate = delegate
        self._index = _FastInitialSourceSearchIndex(source_root, cache_root, source_revision)
        self._source_root = self._index.source_root

    def invalidate_source_search(self) -> None:
        self._index.invalidate()

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        return await self._delegate.list_tools(server, controls)

    async def call(
        self,
        server: McpServerSpec,
        tool: NativeTool,
        arguments: Mapping[str, object],
        controls: OperationControls,
    ) -> NativeReply:
        if not self._can_index(server, tool, arguments):
            return await self._delegate.call(server, tool, arguments, controls)

        pattern = arguments["pattern"]
        max_results = arguments["max_results"]
        case_insensitive = arguments["case_insensitive"]
        assert isinstance(pattern, str)
        assert isinstance(max_results, int) and not isinstance(max_results, bool)
        assert isinstance(case_insensitive, bool)

        started = monotonic()
        if _unsafe_top_level_repeat_chain(pattern):
            return NativeReply(
                payload={"ok": False, "error": "unsafe source search regex is not allowed"},
                duration_seconds=monotonic() - started,
            )

        timeout = _effective_timeout(controls)
        if timeout <= 0:
            raise McpTransportError(
                TransportFailureKind.TIMEOUT,
                "indexed MCP search deadline already elapsed",
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            raise McpTransportError(
                TransportFailureKind.CANCELLED,
                "indexed MCP search was cancelled",
            )

        stop = Event()

        def cancelled() -> bool:
            return stop.is_set() or (
                controls.cancellation is not None and controls.cancellation.is_cancelled
            )

        worker = asyncio.create_task(
            asyncio.to_thread(
                self._index.search,
                pattern,
                max_results=max_results,
                case_insensitive=case_insensitive,
                cancelled=cancelled,
            )
        )
        try:
            indexed = await asyncio.wait_for(asyncio.shield(worker), timeout=timeout)
        except TimeoutError:
            stop.set()
            with suppress(BaseException):
                await worker
            raise McpTransportError(
                TransportFailureKind.TIMEOUT,
                "indexed MCP search exceeded its timeout/deadline",
            ) from None
        except asyncio.CancelledError:
            stop.set()
            with suppress(BaseException):
                await worker
            raise
        except SourceSearchIndexCancelled:
            raise McpTransportError(
                TransportFailureKind.CANCELLED,
                "indexed MCP search was cancelled",
            ) from None
        except SourceSearchIndexError as exc:
            if exc.invalid_pattern:
                return NativeReply(
                    payload={"ok": False, "error": str(exc)},
                    duration_seconds=monotonic() - started,
                )
            raise McpTransportError(
                TransportFailureKind.PROTOCOL,
                str(exc),
            ) from exc

        hits = [
            {
                "path": str(self._source_root / match.path.value),
                "rel": match.path.value,
                "root": str(self._source_root),
                "line": match.line,
                "text": match.excerpt,
            }
            for match in indexed.matches
        ]
        return NativeReply(
            payload={
                "ok": True,
                "count": len(hits),
                "hits": hits,
                "truncated": len(hits) >= max_results,
            },
            duration_seconds=monotonic() - started,
        )

    async def close(self) -> None:
        await self._delegate.close()

    @staticmethod
    def _can_index(
        server: McpServerSpec,
        tool: NativeTool,
        arguments: Mapping[str, object],
    ) -> bool:
        if server.server is not NativeServer.FILES or tool is not NativeTool.FILES_SEARCH:
            return False
        pattern = arguments.get("pattern")
        glob = arguments.get("glob")
        max_results = arguments.get("max_results")
        case_insensitive = arguments.get("case_insensitive")
        return (
            isinstance(pattern, str)
            and glob == _INDEXED_GLOB
            and isinstance(max_results, int)
            and not isinstance(max_results, bool)
            and max_results > 0
            and isinstance(case_insensitive, bool)
        )


def _unsafe_top_level_repeat_chain(pattern: str) -> bool:
    """Reject long top-level unbounded-repeat chains before Python's regex engine."""

    repeats = 0
    depth = 0
    escaped = False
    in_class = False
    for char in pattern:
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if in_class:
            if char == "]":
                in_class = False
            continue
        if char == "[":
            in_class = True
            continue
        if char == "(":
            depth += 1
            continue
        if char == ")" and depth:
            depth -= 1
            continue
        if depth:
            continue
        if char == "|":
            repeats = 0
            continue
        if char in {"*", "+"}:
            repeats += 1
            if repeats >= _MAX_TOP_LEVEL_UNBOUNDED_REPEATS:
                return True
    return False


def _effective_timeout(controls: OperationControls) -> float:
    values: list[float] = []
    if controls.timeout_seconds is not None:
        values.append(controls.timeout_seconds)
    if controls.deadline is not None:
        from datetime import datetime

        values.append((controls.deadline - datetime.now(controls.deadline.tzinfo)).total_seconds())
    return min(values) if values else 0.0


__all__ = ["IndexedSourceMcpTransport"]
