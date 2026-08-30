from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from threading import Event
from time import monotonic

from tools.onec import OperationControls

from .source_search_index import (
    PersistentSourceSearchIndex,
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
        self._index = PersistentSourceSearchIndex(source_root, cache_root, source_revision)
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

        started = monotonic()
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


def _effective_timeout(controls: OperationControls) -> float:
    values: list[float] = []
    if controls.timeout_seconds is not None:
        values.append(controls.timeout_seconds)
    if controls.deadline is not None:
        from datetime import datetime

        values.append((controls.deadline - datetime.now(controls.deadline.tzinfo)).total_seconds())
    return min(values) if values else 0.0


__all__ = ["IndexedSourceMcpTransport"]
