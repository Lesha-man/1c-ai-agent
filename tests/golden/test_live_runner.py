from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from agent.change_policy import ChangeMode
from tests.golden.benchmark import BenchmarkError
from tests.golden.live_runner import (
    _create_output_root,
    _task_runtime_config,
    _verification_targets,
)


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


def test_managed_form_golden_task_uses_task_owned_extension(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    class Config:
        def with_overrides(self, **kwargs: object) -> dict[str, object]:
            captured.update(kwargs)
            return kwargs

    result = cast(
        dict[str, object],
        cast(Any, _task_runtime_config)(
            "form-simple-control",
            cast(Any, Config()),
            workspace_root=tmp_path / "workspace",
            runtime_root=tmp_path / "runtime",
            max_attempts=1,
        ),
    )

    assert result["change_mode"] is ChangeMode.EXTENSION_FIRST
    assert result["allow_direct_fallback"] is False
    extension = cast(Path, result["extension_source_root"])
    assert extension.name == "TestExtension"
    assert result["extension_name"] == "OneCAITestExtension"


def test_non_form_golden_task_keeps_direct_compatibility(tmp_path: Path) -> None:
    class Config:
        def with_overrides(self, **kwargs: object) -> dict[str, object]:
            return kwargs

    result = cast(
        dict[str, object],
        cast(Any, _task_runtime_config)(
            "code-business-rule",
            cast(Any, Config()),
            workspace_root=tmp_path / "workspace",
            runtime_root=tmp_path / "runtime",
            max_attempts=1,
        ),
    )

    assert result["change_mode"] is ChangeMode.DIRECT
    assert "extension_source_root" not in result
