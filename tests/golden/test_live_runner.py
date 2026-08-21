from __future__ import annotations

from pathlib import Path

import pytest

from tests.golden.benchmark import BenchmarkError
from tests.golden.live_runner import _create_output_root, _verification_targets


def test_verification_targets_are_derived_from_public_mutation_scope() -> None:
    code = _verification_targets(
        {
            "task_id": "code",
            "mutation_scope": {"allowed": ["CommonModules/М/Ext/Module.bsl"]},
        }
    )
    form = _verification_targets(
        {
            "task_id": "form",
            "mutation_scope": {"allowed": ["Catalogs/GoldenItem/Forms/ItemForm/**"]},
        }
    )

    assert [item.reference for item in code] == ["CommonModule.М"]
    assert [item.reference for item in form] == ["Catalog.GoldenItem"]


def test_live_output_root_must_be_fresh_and_outside_repository(tmp_path: Path) -> None:
    output = _create_output_root(tmp_path / "product-alpha")
    assert output.is_dir()
    assert (output / "tasks").is_dir()

    with pytest.raises(BenchmarkError, match="must not already exist"):
        _create_output_root(output)
