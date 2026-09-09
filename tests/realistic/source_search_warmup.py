from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path
from threading import Event
from time import perf_counter

from integrations.onec_mcp.indexed_transport import _FastInitialSourceSearchIndex
from integrations.onec_mcp.metadata_adapter import _source_index_root
from integrations.onec_mcp.source_search_index import SourceIndexRefresh

DEFAULT_WARMUP_TIMEOUT_SECONDS = 1200.0


async def warm_realistic_source_search(
    source_root: Path,
    source_revision: str,
    *,
    timeout_seconds: float = DEFAULT_WARMUP_TIMEOUT_SECONDS,
) -> SourceIndexRefresh:
    """Build or incrementally refresh the persistent production files_search cache.

    Realistic owner configurations are large enough that repeatedly scanning the entire
    exported source under a planner-facing operation deadline is not reliable. Pay the
    full SQLite/FTS construction cost before model work instead. Content-addressed source
    revisions reuse the same cache across fresh trusted copies, and a later seeded or
    product mutation is handled by the normal incremental refresh in production search.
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

    worker = asyncio.create_task(
        asyncio.to_thread(index.refresh, cancelled=stop.is_set),
        name="realistic-source-search-warmup",
    )
    try:
        result = await asyncio.wait_for(asyncio.shield(worker), timeout=timeout_seconds)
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
        f"mode=persistent-refresh files={result.files} added={result.added} "
        f"changed={result.changed} removed={result.removed} unchanged={result.unchanged} "
        f"bytes_read={result.bytes_read}",
        flush=True,
    )
    return result


__all__ = ["DEFAULT_WARMUP_TIMEOUT_SECONDS", "warm_realistic_source_search"]
