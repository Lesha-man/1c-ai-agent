from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any, cast

import pytest

from tests.golden import pack as golden_pack
from tests.golden.pack import (
    GoldenPackError,
    load_tasks,
    materialize_task,
    validate_mutation_paths,
    validate_pack,
)


def _task(task_id: str) -> dict[str, object]:
    return next(task for task in load_tasks() if task["task_id"] == task_id)


def test_pack_is_valid_and_exposes_current_coverage() -> None:
    report = validate_pack()

    assert report["schema_version"] == 1
    assert report["task_count"] == 11
    assert set(report["supported_task_ids"]) == {
        "code-business-rule",
        "code-derived-value",
        "discovery-indirect-module",
        "retry-designer-failure",
        "retry-enterprise-failure",
        "metadata-simple-attribute",
        "form-simple-control",
        "docs-string-prefix-api",
        "docs-value-filled-api",
        "docs-string-find-api",
    }
    assert set(report["not_supported_task_ids"]) == {"mixed-code-metadata"}
    assert report["coverage"]["retry"] == "active"
    assert report["coverage"]["enterprise-acceptance"] == "active"
    assert report["coverage"]["cleanup-recovery"] == "active"
    assert report["coverage"]["metadata"] == "active"
    assert report["coverage"]["documentation"] == "active"
    assert report["coverage"]["mixed"] == "not-supported-yet"
    assert report["coverage"]["forms"] == "active"


def test_materialization_is_fresh_and_order_independent(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"

    first_result = materialize_task("code-business-rule", first)
    second_result = materialize_task("code-derived-value", second)

    assert first_result["baseline_sha256"] == second_result["baseline_sha256"]
    assert (first / ".golden-run.json").is_file()
    assert (second / ".golden-run.json").is_file()
    assert json.loads((first / ".golden-run.json").read_text(encoding="utf-8"))["task_id"] == (
        "code-business-rule"
    )
    assert json.loads((second / ".golden-run.json").read_text(encoding="utf-8"))["task_id"] == (
        "code-derived-value"
    )


def test_retry_tasks_materialize_after_repair_loop_merge(tmp_path: Path) -> None:
    designer = materialize_task("retry-designer-failure", tmp_path / "retry-designer")
    enterprise = materialize_task("retry-enterprise-failure", tmp_path / "retry-enterprise")

    assert designer["task_id"] == "retry-designer-failure"
    assert enterprise["task_id"] == "retry-enterprise-failure"


def test_form_task_materializes_after_managed_form_merge(tmp_path: Path) -> None:
    result = materialize_task("form-simple-control", tmp_path / "form-simple-control")

    assert result["task_id"] == "form-simple-control"


def test_materializer_rejects_not_yet_supported_mixed_task(tmp_path: Path) -> None:
    with pytest.raises(GoldenPackError, match="not supported yet"):
        materialize_task("mixed-code-metadata", tmp_path / "mixed-code-metadata")


def test_documentation_tasks_materialize_without_exposing_hidden_oracle(tmp_path: Path) -> None:
    for task_id in (
        "docs-string-prefix-api",
        "docs-value-filled-api",
        "docs-string-find-api",
    ):
        destination = tmp_path / task_id
        result = materialize_task(task_id, destination)
        run_manifest = json.loads((destination / ".golden-run.json").read_text(encoding="utf-8"))

        assert result["task_id"] == task_id
        assert "documentation_evidence" not in run_manifest
        assert "oracles" not in run_manifest


def test_standard_validator_and_materializer_enforce_documentation_extension(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    oracles: list[dict[str, Any]] = [deepcopy(item) for item in golden_pack.load_oracles()]
    target = next(item for item in oracles if item["task_id"] == "docs-string-prefix-api")
    documentation = cast(dict[str, Any], target["documentation_evidence"])
    documentation["requested_version"] = "8.3.26"
    monkeypatch.setattr(golden_pack, "load_oracles", lambda: tuple(oracles))

    with pytest.raises(GoldenPackError, match="disagrees with configured platform"):
        validate_pack()

    destination = tmp_path / "invalid-doc-pack"
    with pytest.raises(GoldenPackError, match="disagrees with configured platform"):
        materialize_task("docs-string-prefix-api", destination)
    assert not destination.exists()


def test_form_task_mutation_scope_is_extension_only() -> None:
    task = _task("form-simple-control")

    validate_mutation_paths(
        task,
        [
            "extension/Catalogs/GoldenItem.xml",
            "extension/Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml",
        ],
    )
    with pytest.raises(GoldenPackError, match="outside|forbidden"):
        validate_mutation_paths(
            task,
            ["base_configuration/Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml"],
        )


def test_mutation_guard_rejects_oracle_and_unrelated_paths() -> None:
    task = _task("code-business-rule")

    validate_mutation_paths(task, ["CommonModules/М/Ext/Module.bsl"])
    with pytest.raises(GoldenPackError, match="forbidden"):
        validate_mutation_paths(task, ["CommonModules/Второй/Ext/Module.bsl"])
    with pytest.raises(GoldenPackError, match="outside"):
        validate_mutation_paths(task, ["Configuration.xml"])


def test_every_supported_task_has_hidden_negative_control() -> None:
    data_root = Path(__file__).parent / "data"
    oracles = json.loads((data_root / "oracles.json").read_text(encoding="utf-8"))["oracles"]
    by_task = {oracle["task_id"]: oracle for oracle in oracles}

    for task in load_tasks():
        if task["eligibility"] != "supported":
            continue
        assertions = by_task[task["task_id"]]["assertions"]
        assert any(item["kind"] == "negative-control" for item in assertions)
        assert all("content" not in item for item in assertions)
