from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path
from threading import Event
from time import perf_counter

from integrations.onec_mcp.indexed_transport import _FastInitialSourceSearchIndex
from integrations.onec_mcp.metadata_adapter import _source_index_root
from integrations.onec_mcp.source_search_index import SourceIndexRefresh

DEFAULT_WARMUP_TIMEOUT_SECONDS = 300.0


async def warm_realistic_source_search(
    source_root: Path,
    source_revision: str,
    *,
    timeout_seconds: float = DEFAULT_WARMUP_TIMEOUT_SECONDS,
) -> SourceIndexRefresh:
    """Prepare the exact production files_search path before paid model dispatch.

    A complete persistent cache is refreshed normally. A large cold tree is intentionally
    left in production ``cold-live-scan`` mode instead of prebuilding every SQLite/FTS row
    before the model can perform its first literal discovery search.
    """

    if timeout_seconds <= 0:
        raise ValueError("realistic source-search warm-up timeout must be positive")
    revision = source_revision.strip()
    if not revision:
        raise ValueError("realistic source-search warm-up requires a source revision")

    source = source_root.resolve(strict=True)
    stop = Event()
    index = _FastInitialSourceSearchIndex(source, _source_index_root(), revision)
    started = perf_counter()
    print("Realistic preparation: phase=source-search-warmup state=started", flush=True)

    def prepare() -> tuple[str, SourceIndexRefresh]:
        if index.cold_live_scan_required(cancelled=stop.is_set):
            return (
                "cold-live-scan",
                SourceIndexRefresh(0, 0, 0, 0, 0, 0, performed=False),
            )
        return "persistent-refresh", index.refresh(cancelled=stop.is_set)

    worker = asyncio.create_task(
        asyncio.to_thread(prepare),
        name="realistic-source-search-warmup",
    )
    try:
        mode, result = await asyncio.wait_for(asyncio.shield(worker), timeout=timeout_seconds)
    except TimeoutError:
        stop.set()
        with suppress(BaseException):
            await worker
        raise RuntimeError(
            "realistic source-search warm-up exceeded its bounded pre-model timeout"
        ) from None
    finally:
        elapsed = max(0.0, perf_counter() - started)
        print(
            "Realistic preparation: phase=source-search-warmup state=completed "
            f"elapsed_seconds={elapsed:.3f}",
            flush=True,
        )

    print(
        "Realistic source-search warm-up: "
        f"mode={mode} files={result.files} added={result.added} changed={result.changed} "
        f"removed={result.removed} unchanged={result.unchanged} "
        f"bytes_read={result.bytes_read}",
        flush=True,
    )
    return result


__all__ = ["DEFAULT_WARMUP_TIMEOUT_SECONDS", "warm_realistic_source_search"]
