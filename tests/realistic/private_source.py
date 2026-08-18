from __future__ import annotations

from pathlib import Path

from .private_tasks import (
    RealisticPackError,
    bind_source_root,
    compare_snapshot,
    snapshot_tree,
    validate_source_root,
)

_BASELINES: dict[Path, dict[str, str]] = {}


def attest_source_checkout(source_checkout: Path) -> Path:
    root = validate_source_root(source_checkout)
    baseline = _BASELINES.get(root)
    if baseline is None:
        _BASELINES[root] = snapshot_tree(root)
    elif not compare_snapshot(baseline, root).exact:
        raise RealisticPackError("private realistic source changed during candidate execution")
    bind_source_root(root)
    return root


__all__ = ["attest_source_checkout"]
