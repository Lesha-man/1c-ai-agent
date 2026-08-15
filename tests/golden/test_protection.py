from __future__ import annotations

from pathlib import Path

import pytest

from tests.golden.pack import GoldenPackError
from tests.golden.protection import (
    snapshot_protected_repository,
    verify_protected_repository,
)


def _protected_fixture(root: Path) -> tuple[str, ...]:
    (root / "tests" / "golden" / "data").mkdir(parents=True)
    (root / "tests" / "golden" / "data" / "tasks.json").write_text(
        '{"tasks": []}\n', encoding="utf-8"
    )
    (root / "fixtures" / "onec" / "TestConfiguration").mkdir(parents=True)
    (root / "fixtures" / "onec" / "TestConfiguration" / "Configuration.xml").write_text(
        "<fixture/>\n", encoding="utf-8"
    )
    return ("tests/golden/", "fixtures/onec/TestConfiguration/")


def test_protected_snapshot_detects_benchmark_source_mutation(tmp_path: Path) -> None:
    paths = _protected_fixture(tmp_path)
    snapshot = snapshot_protected_repository(root=tmp_path, paths=paths)

    (tmp_path / "tests" / "golden" / "data" / "tasks.json").write_text(
        '{"tasks": [{"weakened": true}]}\n', encoding="utf-8"
    )

    with pytest.raises(GoldenPackError, match="source changed"):
        verify_protected_repository(snapshot, root=tmp_path)


def test_protected_snapshot_ignores_runtime_cache_files(tmp_path: Path) -> None:
    paths = _protected_fixture(tmp_path)
    snapshot = snapshot_protected_repository(root=tmp_path, paths=paths)
    cache = tmp_path / "tests" / "golden" / "__pycache__"
    cache.mkdir()
    (cache / "pack.cpython-311.pyc").write_bytes(b"runtime cache")

    verify_protected_repository(snapshot, root=tmp_path)


def test_protected_snapshot_detects_added_benchmark_file(tmp_path: Path) -> None:
    paths = _protected_fixture(tmp_path)
    snapshot = snapshot_protected_repository(root=tmp_path, paths=paths)
    (tmp_path / "tests" / "golden" / "data" / "replacement-oracle.json").write_text(
        "{}\n", encoding="utf-8"
    )

    with pytest.raises(GoldenPackError, match="source changed"):
        verify_protected_repository(snapshot, root=tmp_path)
