from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[2]
DATA_ROOT = ROOT / "tests" / "golden" / "data"
_REQUIRED_FAMILIES = frozenset(
    {
        "code-only",
        "discovery",
        "retry",
        "designer-validation",
        "enterprise-acceptance",
        "metadata",
        "forms",
        "mixed",
        "cleanup-recovery",
    }
)
_AUTHORITATIVE_KINDS = frozenset(
    {"source-semantic", "designer", "enterprise", "metadata", "negative-control"}
)
_REQUIRED_TASK_KEYS = frozenset(
    {
        "task_id",
        "task_version",
        "family",
        "fixture_id",
        "fixture_version",
        "request",
        "capability_prerequisites",
        "eligibility",
        "mutation_scope",
        "acceptance_criteria",
        "verification_methods",
        "budget",
        "expected_cleanup",
        "tags",
    }
)


class GoldenPackError(ValueError):
    pass


def _load_json(name: str) -> dict[str, Any]:
    path = DATA_ROOT / name
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GoldenPackError(f"cannot read golden pack data {name}: {exc}") from exc
    if not isinstance(value, dict):
        raise GoldenPackError(f"{name} must contain a JSON object")
    return cast(dict[str, Any], value)


def load_manifest() -> dict[str, Any]:
    return _load_json("manifest.json")


def load_tasks() -> tuple[dict[str, Any], ...]:
    document = _load_json("tasks.json")
    value = document.get("tasks")
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise GoldenPackError("tasks.json tasks must be an array of objects")
    return tuple(cast(dict[str, Any], item) for item in value)


def load_oracles() -> tuple[dict[str, Any], ...]:
    document = _load_json("oracles.json")
    value = document.get("oracles")
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise GoldenPackError("oracles.json oracles must be an array of objects")
    return tuple(cast(dict[str, Any], item) for item in value)


def load_coverage() -> tuple[dict[str, Any], ...]:
    document = _load_json("coverage.json")
    value = document.get("families")
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise GoldenPackError("coverage.json families must be an array of objects")
    return tuple(cast(dict[str, Any], item) for item in value)


def _strings(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise GoldenPackError(f"{label} must be a non-empty string array")
    return tuple(cast(str, item) for item in value)


def _mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise GoldenPackError(f"{label} must be an object")
    return cast(dict[str, Any], value)


def _eligible(task: Mapping[str, Any], manifest: Mapping[str, Any]) -> bool:
    sources = _mapping(manifest.get("capability_sources"), "capability_sources")
    merged_raw = manifest.get("merged_issue_numbers")
    if not isinstance(merged_raw, list) or any(
        isinstance(item, bool) or not isinstance(item, int) for item in merged_raw
    ):
        raise GoldenPackError("merged_issue_numbers must be an integer array")
    merged = set(cast(list[int], merged_raw))
    prerequisites = _strings(task.get("capability_prerequisites"), "capability_prerequisites")
    for capability in prerequisites:
        issue = sources.get(capability)
        if isinstance(issue, bool) or not isinstance(issue, int):
            raise GoldenPackError(f"unknown capability prerequisite: {capability}")
        if issue not in merged:
            return False
    return True


def _is_path_match(path: str, pattern: str) -> bool:
    if pattern.endswith("/**"):
        prefix = pattern[:-3].rstrip("/")
        return path == prefix or path.startswith(prefix + "/")
    return path == pattern


def validate_mutation_paths(task: Mapping[str, Any], changed_paths: Iterable[str]) -> None:
    scope = _mapping(task.get("mutation_scope"), "mutation_scope")
    allowed = _strings(scope.get("allowed"), "mutation_scope.allowed")
    forbidden = _strings(scope.get("forbidden"), "mutation_scope.forbidden")
    for changed in changed_paths:
        if any(_is_path_match(changed, pattern) for pattern in forbidden):
            raise GoldenPackError(f"forbidden golden task mutation: {changed}")
        if not any(_is_path_match(changed, pattern) for pattern in allowed):
            raise GoldenPackError(f"mutation is outside golden task scope: {changed}")


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    files = sorted(path for path in root.rglob("*") if path.is_file())
    for path in files:
        relative = path.relative_to(root).as_posix().encode("utf-8")
        data = path.read_bytes()
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def _task_index(tasks: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    index: dict[str, Mapping[str, Any]] = {}
    for task in tasks:
        task_id = task.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise GoldenPackError("task_id must be a non-empty string")
        if task_id in index:
            raise GoldenPackError(f"duplicate task_id: {task_id}")
        index[task_id] = task
    return index


def validate_pack() -> dict[str, Any]:
    manifest = load_manifest()
    tasks = load_tasks()
    oracles = load_oracles()
    coverage = load_coverage()
    if manifest.get("schema_version") != 1:
        raise GoldenPackError("unsupported golden manifest schema_version")
    task_index = _task_index(tasks)

    fixture = _mapping(manifest.get("fixture"), "fixture")
    fixture_root_value = fixture.get("source_root")
    if not isinstance(fixture_root_value, str) or not fixture_root_value:
        raise GoldenPackError("fixture.source_root must be a non-empty string")
    fixture_root = ROOT / fixture_root_value
    if not fixture_root.is_dir():
        raise GoldenPackError("golden fixture source_root is missing")
    for relative in _strings(fixture.get("required_files"), "fixture.required_files"):
        if not (fixture_root / relative).is_file():
            raise GoldenPackError(f"golden fixture required file is missing: {relative}")

    oracle_index: dict[str, Mapping[str, Any]] = {}
    for oracle in oracles:
        task_id = oracle.get("task_id")
        if not isinstance(task_id, str) or task_id not in task_index:
            raise GoldenPackError("oracle references an unknown task")
        if task_id in oracle_index:
            raise GoldenPackError(f"duplicate oracle for task {task_id}")
        assertions = oracle.get("assertions")
        if not isinstance(assertions, list) or not assertions:
            raise GoldenPackError(f"oracle {task_id} requires assertions")
        if any(not isinstance(item, dict) for item in assertions):
            raise GoldenPackError(f"oracle {task_id} assertions must be objects")
        assertion_objects = tuple(cast(dict[str, Any], item) for item in assertions)
        if not any(
            item.get("kind") in _AUTHORITATIVE_KINDS and item.get("authoritative") is True
            for item in assertion_objects
        ):
            raise GoldenPackError(f"oracle {task_id} lacks authoritative acceptance")
        if not any(item.get("kind") == "negative-control" for item in assertion_objects):
            raise GoldenPackError(f"oracle {task_id} lacks a negative/control assertion")
        oracle_index[task_id] = oracle
    if set(oracle_index) != set(task_index):
        raise GoldenPackError("every golden task must have exactly one hidden oracle")

    supported_code = 0
    supported_discovery = 0
    for task_id, task in task_index.items():
        missing = _REQUIRED_TASK_KEYS - set(task)
        if missing:
            raise GoldenPackError(f"task {task_id} misses keys: {sorted(missing)}")
        request = task.get("request")
        if not isinstance(request, str) or len(request.strip()) < 20:
            raise GoldenPackError(f"task {task_id} request is not a realistic user request")
        expected = "supported" if _eligible(task, manifest) else "not-supported-yet"
        if task.get("eligibility") != expected:
            raise GoldenPackError(
                f"task {task_id} eligibility must be {expected}, got {task.get('eligibility')}"
            )
        scope = _mapping(task.get("mutation_scope"), f"{task_id}.mutation_scope")
        allowed = _strings(scope.get("allowed"), f"{task_id}.mutation_scope.allowed")
        forbidden = _strings(scope.get("forbidden"), f"{task_id}.mutation_scope.forbidden")
        if any(
            _is_path_match(path, pattern) or _is_path_match(pattern, path)
            for path in allowed
            for pattern in forbidden
        ):
            raise GoldenPackError(f"task {task_id} allowed/forbidden scopes overlap")
        if ".golden-run.json" not in forbidden:
            raise GoldenPackError(f"task {task_id} must protect the run manifest")
        criteria = task.get("acceptance_criteria")
        if not isinstance(criteria, list) or not criteria:
            raise GoldenPackError(f"task {task_id} requires acceptance criteria")
        if task.get("eligibility") == "supported":
            if task.get("family") == "code-only":
                supported_code += 1
            if task.get("family") == "discovery":
                supported_discovery += 1
    if supported_code < 2:
        raise GoldenPackError("golden pack requires at least two supported code-only tasks")
    if supported_discovery < 1:
        raise GoldenPackError("golden pack requires a supported discovery task")

    coverage_index: dict[str, Mapping[str, Any]] = {}
    for item in coverage:
        family = item.get("family")
        if not isinstance(family, str) or not family:
            raise GoldenPackError("coverage family must be a non-empty string")
        if family in coverage_index:
            raise GoldenPackError(f"duplicate coverage family: {family}")
        task_ids = _strings(item.get("task_ids"), f"coverage {family}.task_ids")
        if any(task_id not in task_index for task_id in task_ids):
            raise GoldenPackError(f"coverage {family} references an unknown task")
        coverage_index[family] = item
    missing_families = _REQUIRED_FAMILIES - set(coverage_index)
    if missing_families:
        raise GoldenPackError(f"coverage report misses families: {sorted(missing_families)}")

    protected = _strings(
        manifest.get("protected_repository_paths"), "protected_repository_paths"
    )
    return {
        "pack_id": manifest.get("pack_id"),
        "pack_version": manifest.get("pack_version"),
        "schema_version": manifest.get("schema_version"),
        "fixture_id": fixture.get("id"),
        "fixture_version": fixture.get("version"),
        "fixture_sha256": _tree_digest(fixture_root),
        "task_count": len(tasks),
        "supported_task_ids": sorted(
            task_id
            for task_id, task in task_index.items()
            if task.get("eligibility") == "supported"
        ),
        "not_supported_task_ids": sorted(
            task_id
            for task_id, task in task_index.items()
            if task.get("eligibility") == "not-supported-yet"
        ),
        "coverage": {
            family: item.get("status") for family, item in sorted(coverage_index.items())
        },
        "protected_repository_paths": list(protected),
    }


def materialize_task(task_id: str, destination: Path) -> dict[str, Any]:
    report = validate_pack()
    manifest = load_manifest()
    tasks = _task_index(load_tasks())
    task = tasks.get(task_id)
    if task is None:
        raise GoldenPackError(f"unknown golden task: {task_id}")
    if task.get("eligibility") != "supported":
        raise GoldenPackError(f"golden task is not supported yet: {task_id}")

    destination = destination.expanduser().resolve()
    repository = ROOT.resolve()
    if destination == repository or repository in destination.parents:
        raise GoldenPackError("golden run destination must be outside the repository")
    if destination.exists():
        raise GoldenPackError("golden run destination must not already exist")

    fixture = _mapping(manifest.get("fixture"), "fixture")
    fixture_root = ROOT / cast(str, fixture["source_root"])
    shutil.copytree(fixture_root, destination)
    baseline_sha = _tree_digest(destination)
    run_manifest = {
        "schema_version": 1,
        "task_id": task_id,
        "task_version": task["task_version"],
        "pack_id": manifest["pack_id"],
        "pack_version": manifest["pack_version"],
        "fixture_id": fixture["id"],
        "fixture_version": fixture["version"],
        "baseline_sha256": baseline_sha,
        "allowed_mutations": _mapping(task["mutation_scope"], "mutation_scope")["allowed"],
        "forbidden_mutations": _mapping(task["mutation_scope"], "mutation_scope")["forbidden"],
        "expected_cleanup": task["expected_cleanup"],
    }
    (destination / ".golden-run.json").write_text(
        json.dumps(run_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return {
        "task_id": task_id,
        "destination": str(destination),
        "baseline_sha256": baseline_sha,
        "pack_version": report["pack_version"],
    }
