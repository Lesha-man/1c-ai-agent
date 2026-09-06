from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from integrations.onec_mcp.indexed_transport import _FastInitialSourceSearchIndex
from tests.realistic import source_search_warmup as warmup_module


def _write_source(root: Path) -> None:
    module = root / "Catalogs" / "A" / "Ext" / "ObjectModule.bsl"
    metadata = root / "Catalogs" / "A.xml"
    module.parent.mkdir(parents=True, exist_ok=True)
    metadata.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("Procedure Demo()\nEndProcedure\n", encoding="utf-8")
    metadata.write_text("<Catalog><Name>A</Name></Catalog>\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_full_warmup_reuses_content_revision_and_refreshes_only_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_a = tmp_path / "source-a"
    source_b = tmp_path / "source-b"
    cache = tmp_path / "cache"
    revision = "a" * 64
    _write_source(source_a)
    monkeypatch.setattr(warmup_module, "_source_index_root", lambda: cache)

    first = await warmup_module.warm_realistic_source_search(
        source_a,
        revision,
        timeout_seconds=10.0,
    )
    expected_bytes = sum(
        path.stat().st_size
        for path in source_a.rglob("*")
        if path.is_file() and path.suffix.casefold() in {".bsl", ".xml", ".mdo"}
    )
    assert first.performed
    assert first.added == 2
    assert first.changed == 0
    assert first.bytes_read == expected_bytes

    first_index = _FastInitialSourceSearchIndex(source_a, cache, revision)
    assert first_index._persistent_cache_ready()

    shutil.copytree(source_a, source_b, copy_function=shutil.copy2)
    second_index = _FastInitialSourceSearchIndex(source_b, cache, revision)
    assert second_index.path == first_index.path

    second = await warmup_module.warm_realistic_source_search(
        source_b,
        revision,
        timeout_seconds=10.0,
    )
    assert second.performed
    assert second.added == 0
    assert second.changed == 0
    assert second.removed == 0
    assert second.unchanged == 2
    assert second.bytes_read == 0

    changed = source_b / "Catalogs" / "A" / "Ext" / "ObjectModule.bsl"
    changed.write_text(
        'Procedure Demo()\n    Message("changed");\nEndProcedure\n',
        encoding="utf-8",
    )

    third = await warmup_module.warm_realistic_source_search(
        source_b,
        revision,
        timeout_seconds=10.0,
    )
    assert third.performed
    assert third.added == 0
    assert third.changed == 1
    assert third.removed == 0
    assert third.unchanged == 1
    assert third.bytes_read == changed.stat().st_size
