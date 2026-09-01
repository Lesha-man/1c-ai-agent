from __future__ import annotations

import asyncio
import os
import stat
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from threading import Event
from time import monotonic

from tools.onec import OperationControls

from .._workspace_change_token import file_change_token
from . import source_search_index as source_index_module
from .source_search_index import (
    PersistentSourceSearchIndex,
    SourceIndexRefresh,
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


class _FastInitialSourceSearchIndex(PersistentSourceSearchIndex):
    """Avoid native per-file ChangeTime opens until a product mutation occurs.

    A fresh/reopened index has no in-process ChangeTime observation to compare against,
    so the base implementation already treats matching size/mtime as sufficient for
    persistent-cache reuse. Computing 30k native ChangeTime values in that state is
    therefore pure overhead. After any explicit product invalidation we restore the
    native tokens before refresh, preserving the same-size/restored-mtime guard.
    """

    def __init__(self, source_root: Path, cache_root: Path, source_revision: str) -> None:
        self._native_change_tokens_required = False
        super().__init__(source_root, cache_root, source_revision)

    def invalidate(self) -> None:
        self._native_change_tokens_required = True
        super().invalidate()

    def refresh(self, *, cancelled: Callable[[], bool] | None = None) -> SourceIndexRefresh:
        result = super().refresh(cancelled=cancelled)
        self._native_change_tokens_required = False
        return result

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
