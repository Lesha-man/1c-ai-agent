from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, cast

import pytest

from tests.golden import pack
from tests.golden.pack import GoldenPackError


def _task_index() -> dict[str, dict[str, Any]]:
    return {item["task_id"]: item for item in pack.load_tasks()}


def test_enterprise_retry_task_requires_requested_source_state() -> None:
    task = _task_index()["retry-enterprise-failure"]
    criteria = {item["criterion_id"] for item in task["acceptance_criteria"]}
    oracle = next(
        item for item in pack.load_oracles() if item["task_id"] == "retry-enterprise-failure"
    )
    assertions = {item["assertion_id"]: item for item in oracle["assertions"]}

    assert "golden-enterprise" in task["request"]
    assert "enterprise-source-state" in criteria
    assert assertions["enterprise-source-state"]["kind"] == "source-semantic"
    assert "golden-enterprise" in assertions["enterprise-source-state"]["expectation"]


def test_task_fixture_contract_must_match_manifest_fixture() -> None:
    task = dict(_task_index()["code-business-rule"])
    fixture = cast(dict[str, Any], pack.load_manifest()["fixture"])
    task["fixture_version"] = "99.0.0"

    with pytest.raises(GoldenPackError, match="fixture_version disagrees"):
        pack._validate_task_fixture("code-business-rule", task, fixture)


def test_validate_pack_rejects_coverage_status_that_contradicts_eligibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coverage = [dict(item) for item in pack.load_coverage()]
    code_only = next(item for item in coverage if item["family"] == "code-only")
    code_only["status"] = "not-supported-yet"
    monkeypatch.setattr(pack, "load_coverage", lambda: tuple(coverage))

    with pytest.raises(GoldenPackError, match="coverage code-only status must be active"):
        pack.validate_pack()


def test_validate_pack_rejects_unknown_coverage_status(monkeypatch: pytest.MonkeyPatch) -> None:
    coverage = [dict(item) for item in pack.load_coverage()]
    coverage[0]["status"] = "maybe"
    monkeypatch.setattr(pack, "load_coverage", lambda: tuple(coverage))

    with pytest.raises(GoldenPackError, match="unsupported status"):
        pack.validate_pack()


def test_collection_loader_rejects_future_schema_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tasks.json").write_text(
        json.dumps({"schema_version": 2, "tasks": []}), encoding="utf-8"
    )
    monkeypatch.setattr(pack, "DATA_ROOT", tmp_path)

    with pytest.raises(GoldenPackError, match="unsupported tasks.json schema_version"):
        pack.load_tasks()


def test_oracle_requires_positive_authoritative_assertion() -> None:
    oracle = {
        "assertions": [
            {
                "assertion_id": "only-negative",
                "kind": "negative-control",
                "authoritative": True,
            }
        ]
    }

    with pytest.raises(GoldenPackError, match="positive authoritative"):
        pack._validate_oracle("example", {}, oracle)


def test_oracle_must_cover_every_required_criterion(monkeypatch: pytest.MonkeyPatch) -> None:
    oracles = [
        {**item, "assertions": [dict(assertion) for assertion in item["assertions"]]}
        for item in pack.load_oracles()
    ]
    enterprise = next(item for item in oracles if item["task_id"] == "retry-enterprise-failure")
    enterprise["assertions"] = [
        assertion
        for assertion in enterprise["assertions"]
        if assertion["assertion_id"] != "designer-clean"
    ]
    monkeypatch.setattr(pack, "load_oracles", lambda: tuple(oracles))

    with pytest.raises(GoldenPackError, match="required criterion designer-clean"):
        pack.validate_pack()


def test_empty_capability_prerequisites_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    tasks = [dict(item) for item in pack.load_tasks()]
    metadata = next(item for item in tasks if item["task_id"] == "metadata-simple-attribute")
    metadata["capability_prerequisites"] = []
    monkeypatch.setattr(pack, "load_tasks", lambda: tuple(tasks))

    with pytest.raises(GoldenPackError, match="non-empty string array"):
        pack.validate_pack()


@pytest.mark.parametrize(
    "budget",
    (
        {},
        {"max_attempts": 0, "max_seconds": 60},
        {"max_attempts": 3, "max_seconds": 0},
        {"max_attempts": 3, "max_seconds": float("inf")},
        {"max_attempts": 11, "max_seconds": 60},
        {"max_attempts": 3, "max_seconds": 3601},
    ),
)
def test_task_budget_requires_positive_bounded_values(budget: object) -> None:
    with pytest.raises(GoldenPackError, match="budget"):
        pack._validate_task_budget("example", budget)


def test_coverage_must_reference_every_task(monkeypatch: pytest.MonkeyPatch) -> None:
    coverage = [{**item, "task_ids": list(item["task_ids"])} for item in pack.load_coverage()]
    for item in coverage:
        item["task_ids"] = [
            task_id for task_id in item["task_ids"] if task_id != "code-derived-value"
        ]
    monkeypatch.setattr(pack, "load_coverage", lambda: tuple(coverage))

    with pytest.raises(GoldenPackError, match="coverage report omits tasks"):
        pack.validate_pack()


def test_fixture_source_cannot_escape_repository_fixture_root() -> None:
    for value in ("../outside", "/tmp/outside", "C:/customer-base"):
        with pytest.raises(GoldenPackError):
            pack._resolve_fixture_root(value)


def test_mutation_scope_rejects_escaping_and_platform_specific_paths() -> None:
    for pattern in ("../outside", "/outside", "C:/outside", "CommonModules\\M\\**"):
        task = {
            "mutation_scope": {
                "allowed": [pattern],
                "forbidden": [".golden-run.json"],
            }
        }
        with pytest.raises(GoldenPackError):
            pack.validate_mutation_paths(task, ["CommonModules/М/Ext/Module.bsl"])

    valid = _task_index()["code-business-rule"]
    with pytest.raises(GoldenPackError):
        pack.validate_mutation_paths(valid, ["../outside"])


def test_metadata_and_mixed_scopes_include_root_metadata_source() -> None:
    tasks = _task_index()

    for task_id in ("metadata-simple-attribute", "mixed-code-metadata"):
        task = tasks[task_id]
        pack.validate_mutation_paths(task, ["Catalogs/GoldenItem.xml"])
        with pytest.raises(GoldenPackError):
            pack.validate_mutation_paths(task, ["Catalogs/Unrelated.xml"])


def test_protection_manifest_must_cover_tasks_validator_and_fixture() -> None:
    fixture = cast(dict[str, Any], pack.load_manifest()["fixture"])
    fixture_root = pack._resolve_fixture_root(fixture["source_root"])

    with pytest.raises(GoldenPackError, match="do not cover benchmark source"):
        pack._validate_protection_coverage(("README.md",), fixture_root)


def test_failed_materialization_removes_only_new_owned_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "owned-golden-run"

    def broken_copytree(source: Path, target: Path, *, dirs_exist_ok: bool = False) -> Path:
        del source, dirs_exist_ok
        (target / "partial.txt").write_text("partial", encoding="utf-8")
        raise OSError("simulated copy failure")

    monkeypatch.setattr(shutil, "copytree", broken_copytree)

    with pytest.raises(GoldenPackError, match="golden materialization failed"):
        pack.materialize_task("code-business-rule", destination)

    assert not destination.exists()


def test_current_pack_passes_hardened_contract_validation() -> None:
    report = pack.validate_pack()

    assert report["coverage"]["retry"] == "active"
    assert report["coverage"]["metadata"] == "active"
    assert report["coverage"]["mixed"] == "not-supported-yet"
    assert report["coverage"]["forms"] == "active"
    assert "retry-enterprise-failure" in report["supported_task_ids"]
    assert "metadata-simple-attribute" in report["supported_task_ids"]
    assert "form-simple-control" in report["supported_task_ids"]
    assert "mixed-code-metadata" not in report["supported_task_ids"]
    assert "mixed-code-metadata" in report["not_supported_task_ids"]
