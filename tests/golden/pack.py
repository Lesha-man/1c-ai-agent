from __future__ import annotations

import hashlib
import json
import math
import shutil
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[2]
DATA_ROOT = ROOT / "tests" / "golden" / "data"
_SCHEMA_VERSION = 1
_MAX_TASK_ATTEMPTS = 10
_MAX_TASK_SECONDS = 3600.0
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
_POSITIVE_AUTHORITATIVE_KINDS = frozenset({"source-semantic", "designer", "enterprise", "metadata"})
_COVERAGE_STATUSES = frozenset({"active", "not-supported-yet"})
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


def _load_versioned_collection(name: str, key: str) -> tuple[dict[str, Any], ...]:
    document = _load_json(name)
    if document.get("schema_version") != _SCHEMA_VERSION:
        raise GoldenPackError(f"unsupported {name} schema_version")
    value = document.get(key)
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise GoldenPackError(f"{name} {key} must be an array of objects")
    return tuple(cast(dict[str, Any], item) for item in value)


def load_manifest() -> dict[str, Any]:
    return _load_json("manifest.json")


def load_tasks() -> tuple[dict[str, Any], ...]:
    return _load_versioned_collection("tasks.json", "tasks")


def load_oracles() -> tuple[dict[str, Any], ...]:
    return _load_versioned_collection("oracles.json", "oracles")


def load_coverage() -> tuple[dict[str, Any], ...]:
    return _load_versioned_collection("coverage.json", "families")


def _strings(value: object, label: str) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or not value
        or any(not isinstance(item, str) or not item for item in value)
    ):
        raise GoldenPackError(f"{label} must be a non-empty string array")
    return tuple(cast(str, item) for item in value)


def _mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise GoldenPackError(f"{label} must be an object")
    return cast(dict[str, Any], value)


def _safe_relative_path(value: str, label: str, *, tree_pattern: bool = False) -> str:
    if not isinstance(value, str) or not value:
        raise GoldenPackError(f"{label} must be a non-empty relative path")
    if "\\" in value or "\x00" in value:
        raise GoldenPackError(f"{label} must use safe portable '/' path separators")
    has_tree_glob = value.endswith("/**")
    if has_tree_glob and not tree_pattern:
        raise GoldenPackError(f"{label} does not allow tree wildcards")
    core = value[:-3] if has_tree_glob else value
    if tree_pattern and any(char in core for char in "*?[]"):
        raise GoldenPackError(f"{label} supports only a trailing '/**' wildcard")
    if not tree_pattern and any(char in core for char in "*?[]"):
        raise GoldenPackError(f"{label} must not contain wildcards")
    components = core.split("/")
    if any(not part or part in {".", ".."} or ":" in part for part in components):
        raise GoldenPackError(f"{label} contains an escaping or ambiguous path component")
    path = PurePosixPath(core)
    if path.is_absolute() or path.as_posix() != core:
        raise GoldenPackError(f"{label} must be a normalized relative path")
    return core + ("/**" if has_tree_glob else "")


def _safe_scope_patterns(value: object, label: str) -> tuple[str, ...]:
    return tuple(
        _safe_relative_path(item, label, tree_pattern=True) for item in _strings(value, label)
    )


def _resolve_fixture_root(source_root: object) -> Path:
    if not isinstance(source_root, str) or not source_root:
        raise GoldenPackError("fixture.source_root must be a non-empty string")
    relative = _safe_relative_path(source_root, "fixture.source_root")
    repository = ROOT.resolve()
    allowed_root = (repository / "fixtures" / "onec").resolve()
    resolved = (repository / relative).resolve()
    if resolved != allowed_root and allowed_root not in resolved.parents:
        raise GoldenPackError("fixture.source_root must remain under fixtures/onec")
    return resolved


def _resolve_fixture_file(fixture_root: Path, relative: str) -> Path:
    safe = _safe_relative_path(relative, "fixture.required_files")
    resolved = (fixture_root / safe).resolve()
    if resolved != fixture_root and fixture_root not in resolved.parents:
        raise GoldenPackError("fixture.required_files entry escapes fixture source_root")
    return resolved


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
        prefix = pattern[:-3]
        return path == prefix or path.startswith(prefix + "/")
    return path == pattern


def validate_mutation_paths(task: Mapping[str, Any], changed_paths: Iterable[str]) -> None:
    scope = _mapping(task.get("mutation_scope"), "mutation_scope")
    allowed = _safe_scope_patterns(scope.get("allowed"), "mutation_scope.allowed")
    forbidden = _safe_scope_patterns(scope.get("forbidden"), "mutation_scope.forbidden")
    for raw_changed in changed_paths:
        changed = _safe_relative_path(raw_changed, "changed mutation path")
        if any(_is_path_match(changed, pattern) for pattern in forbidden):
            raise GoldenPackError(f"forbidden golden task mutation: {changed}")
        if not any(_is_path_match(changed, pattern) for pattern in allowed):
            raise GoldenPackError(f"mutation is outside golden task scope: {changed}")


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    files: list[Path] = []
    for path in root.rglob("*"):
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise GoldenPackError(f"golden fixture contains a link: {path.relative_to(root)}")
        if path.is_file():
            files.append(path)
    for path in sorted(files):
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


def _validate_task_fixture(
    task_id: str, task: Mapping[str, Any], fixture: Mapping[str, Any]
) -> None:
    if task.get("fixture_id") != fixture.get("id"):
        raise GoldenPackError(f"task {task_id} fixture_id disagrees with manifest fixture")
    if task.get("fixture_version") != fixture.get("version"):
        raise GoldenPackError(f"task {task_id} fixture_version disagrees with manifest fixture")


def _validate_task_budget(task_id: str, value: object) -> None:
    budget = _mapping(value, f"task {task_id}.budget")
    attempts = budget.get("max_attempts")
    seconds = budget.get("max_seconds")
    if (
        isinstance(attempts, bool)
        or not isinstance(attempts, int)
        or attempts < 1
        or attempts > _MAX_TASK_ATTEMPTS
    ):
        raise GoldenPackError(
            f"task {task_id} budget.max_attempts must be between 1 and {_MAX_TASK_ATTEMPTS}"
        )
    if (
        isinstance(seconds, bool)
        or not isinstance(seconds, (int, float))
        or not math.isfinite(float(seconds))
        or float(seconds) <= 0
        or float(seconds) > _MAX_TASK_SECONDS
    ):
        raise GoldenPackError(
            f"task {task_id} budget.max_seconds must be finite and between 0 and "
            f"{int(_MAX_TASK_SECONDS)}"
        )


def _validate_oracle(
    task_id: str,
    task: Mapping[str, Any],
    oracle: Mapping[str, Any],
) -> None:
    assertions = oracle.get("assertions")
    if not isinstance(assertions, list) or not assertions:
        raise GoldenPackError(f"oracle {task_id} requires assertions")
    if any(not isinstance(item, dict) for item in assertions):
        raise GoldenPackError(f"oracle {task_id} assertions must be objects")
    assertion_objects = tuple(cast(dict[str, Any], item) for item in assertions)
    assertions_by_id: dict[str, Mapping[str, Any]] = {}
    for assertion in assertion_objects:
        assertion_id = assertion.get("assertion_id")
        if not isinstance(assertion_id, str) or not assertion_id:
            raise GoldenPackError(f"oracle {task_id} assertion_id must be a non-empty string")
        if assertion_id in assertions_by_id:
            raise GoldenPackError(f"oracle {task_id} has duplicate assertion {assertion_id}")
        assertions_by_id[assertion_id] = assertion

    if not any(
        item.get("kind") in _POSITIVE_AUTHORITATIVE_KINDS and item.get("authoritative") is True
        for item in assertion_objects
    ):
        raise GoldenPackError(f"oracle {task_id} lacks positive authoritative acceptance")
    if not any(
        item.get("kind") == "negative-control" and item.get("authoritative") is True
        for item in assertion_objects
    ):
        raise GoldenPackError(f"oracle {task_id} lacks an authoritative negative/control assertion")

    criteria = task.get("acceptance_criteria")
    if (
        not isinstance(criteria, list)
        or not criteria
        or any(not isinstance(item, dict) for item in criteria)
    ):
        raise GoldenPackError(f"task {task_id} requires acceptance criteria objects")
    verification_methods = set(
        _strings(task.get("verification_methods"), f"task {task_id}.verification_methods")
    )
    criterion_ids: set[str] = set()
    for raw_criterion in criteria:
        criterion = cast(dict[str, Any], raw_criterion)
        criterion_id = criterion.get("criterion_id")
        verification = criterion.get("verification")
        required = criterion.get("required")
        if not isinstance(criterion_id, str) or not criterion_id:
            raise GoldenPackError(f"task {task_id} criterion_id must be a non-empty string")
        if criterion_id in criterion_ids:
            raise GoldenPackError(f"task {task_id} has duplicate criterion {criterion_id}")
        criterion_ids.add(criterion_id)
        if not isinstance(verification, str) or verification not in verification_methods:
            raise GoldenPackError(
                f"task {task_id} criterion {criterion_id} uses undeclared verification {verification!r}"
            )
        if not isinstance(required, bool):
            raise GoldenPackError(
                f"task {task_id} criterion {criterion_id} required must be boolean"
            )
        if not required:
            continue
        criterion_assertion = assertions_by_id.get(criterion_id)
        if criterion_assertion is None:
            raise GoldenPackError(
                f"oracle {task_id} lacks assertion for required criterion {criterion_id}"
            )
        if criterion_assertion.get("authoritative") is not True:
            raise GoldenPackError(
                f"oracle {task_id} assertion {criterion_id} must be authoritative"
            )
        if criterion_assertion.get("kind") != verification:
            raise GoldenPackError(
                f"oracle {task_id} assertion {criterion_id} kind must match {verification}"
            )


def _derived_coverage_status(
    task_ids: Sequence[str], task_index: Mapping[str, Mapping[str, Any]]
) -> str:
    return (
        "active"
        if any(task_index[task_id].get("eligibility") == "supported" for task_id in task_ids)
        else "not-supported-yet"
    )


def _repository_relative(path: Path) -> str:
    repository = ROOT.resolve()
    resolved = path.resolve()
    if resolved != repository and repository not in resolved.parents:
        raise GoldenPackError("benchmark source escapes repository root")
    return resolved.relative_to(repository).as_posix()


def _normalize_protected_path(value: str) -> tuple[str, bool]:
    is_directory = value.endswith("/")
    core = value[:-1] if is_directory else value
    safe = _safe_relative_path(core, "protected_repository_paths")
    resolved = (ROOT.resolve() / safe).resolve()
    repository = ROOT.resolve()
    if resolved != repository and repository not in resolved.parents:
        raise GoldenPackError("protected repository path escapes repository root")
    if not resolved.exists():
        raise GoldenPackError(f"protected repository path is missing: {value}")
    return safe, is_directory or resolved.is_dir()


def _validate_protection_coverage(protected: Sequence[str], fixture_root: Path) -> None:
    normalized = tuple(_normalize_protected_path(item) for item in protected)
    required = (
        "tests/golden",
        "scripts/validate-golden-pack.py",
        _repository_relative(fixture_root),
    )
    for required_path in required:
        if not any(
            required_path == path or (is_directory and required_path.startswith(path + "/"))
            for path, is_directory in normalized
        ):
            raise GoldenPackError(
                f"protected_repository_paths do not cover benchmark source: {required_path}"
            )


def _validate_base_pack() -> dict[str, Any]:
    manifest = load_manifest()
    if manifest.get("schema_version") != _SCHEMA_VERSION:
        raise GoldenPackError("unsupported golden manifest schema_version")
    tasks = load_tasks()
    oracles = load_oracles()
    coverage = load_coverage()
    task_index = _task_index(tasks)

    fixture = _mapping(manifest.get("fixture"), "fixture")
    if not isinstance(fixture.get("id"), str) or not fixture.get("id"):
        raise GoldenPackError("fixture.id must be a non-empty string")
    if not isinstance(fixture.get("version"), str) or not fixture.get("version"):
        raise GoldenPackError("fixture.version must be a non-empty string")
    fixture_root = _resolve_fixture_root(fixture.get("source_root"))
    if not fixture_root.is_dir():
        raise GoldenPackError("golden fixture source_root is missing")
    for relative in _strings(fixture.get("required_files"), "fixture.required_files"):
        required_file = _resolve_fixture_file(fixture_root, relative)
        if not required_file.is_file():
            raise GoldenPackError(f"golden fixture required file is missing: {relative}")
    fixture_sha256 = _tree_digest(fixture_root)

    oracle_index: dict[str, Mapping[str, Any]] = {}
    for oracle in oracles:
        task_id = oracle.get("task_id")
        if not isinstance(task_id, str) or task_id not in task_index:
            raise GoldenPackError("oracle references an unknown task")
        if task_id in oracle_index:
            raise GoldenPackError(f"duplicate oracle for task {task_id}")
        oracle_index[task_id] = oracle
    if set(oracle_index) != set(task_index):
        raise GoldenPackError("every golden task must have exactly one hidden oracle")

    supported_code = 0
    supported_discovery = 0
    for task_id, task in task_index.items():
        missing = _REQUIRED_TASK_KEYS - set(task)
        if missing:
            raise GoldenPackError(f"task {task_id} misses keys: {sorted(missing)}")
        _validate_task_fixture(task_id, task, fixture)
        request = task.get("request")
        if not isinstance(request, str) or len(request.strip()) < 20:
            raise GoldenPackError(f"task {task_id} request is not a realistic user request")
        expected = "supported" if _eligible(task, manifest) else "not-supported-yet"
        if task.get("eligibility") != expected:
            raise GoldenPackError(
                f"task {task_id} eligibility must be {expected}, got {task.get('eligibility')}"
            )
        scope = _mapping(task.get("mutation_scope"), f"{task_id}.mutation_scope")
        allowed = _safe_scope_patterns(scope.get("allowed"), f"{task_id}.mutation_scope.allowed")
        forbidden = _safe_scope_patterns(
            scope.get("forbidden"), f"{task_id}.mutation_scope.forbidden"
        )
        if any(
            _is_path_match(path.removesuffix("/**"), pattern)
            or _is_path_match(pattern.removesuffix("/**"), path)
            for path in allowed
            for pattern in forbidden
        ):
            raise GoldenPackError(f"task {task_id} allowed/forbidden scopes overlap")
        if ".golden-run.json" not in forbidden:
            raise GoldenPackError(f"task {task_id} must protect the run manifest")
        _validate_task_budget(task_id, task.get("budget"))
        _validate_oracle(task_id, task, oracle_index[task_id])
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
    derived_coverage: dict[str, str] = {}
    covered_task_ids: set[str] = set()
    for item in coverage:
        family = item.get("family")
        if not isinstance(family, str) or not family:
            raise GoldenPackError("coverage family must be a non-empty string")
        if family in coverage_index:
            raise GoldenPackError(f"duplicate coverage family: {family}")
        task_ids = _strings(item.get("task_ids"), f"coverage {family}.task_ids")
        if any(task_id not in task_index for task_id in task_ids):
            raise GoldenPackError(f"coverage {family} references an unknown task")
        status = item.get("status")
        if status not in _COVERAGE_STATUSES:
            raise GoldenPackError(f"coverage {family} has unsupported status: {status!r}")
        expected_status = _derived_coverage_status(task_ids, task_index)
        if status != expected_status:
            raise GoldenPackError(
                f"coverage {family} status must be {expected_status}, got {status}"
            )
        covered_task_ids.update(task_ids)
        coverage_index[family] = item
        derived_coverage[family] = expected_status
    missing_families = _REQUIRED_FAMILIES - set(coverage_index)
    if missing_families:
        raise GoldenPackError(f"coverage report misses families: {sorted(missing_families)}")
    missing_tasks = set(task_index) - covered_task_ids
    if missing_tasks:
        raise GoldenPackError(f"coverage report omits tasks: {sorted(missing_tasks)}")

    protected = _strings(manifest.get("protected_repository_paths"), "protected_repository_paths")
    _validate_protection_coverage(protected, fixture_root)
    return {
        "pack_id": manifest.get("pack_id"),
        "pack_version": manifest.get("pack_version"),
        "schema_version": manifest.get("schema_version"),
        "fixture_id": fixture.get("id"),
        "fixture_version": fixture.get("version"),
        "fixture_sha256": fixture_sha256,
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
        "coverage": dict(sorted(derived_coverage.items())),
        "protected_repository_paths": list(protected),
    }


def validate_pack() -> dict[str, Any]:
    """Validate the base pack and every active schema extension used by public entry points."""

    report = _validate_base_pack()
    from .documentation import validate_documentation_pack

    validate_documentation_pack(base_report=report)
    return report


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
    if not destination.parent.is_dir():
        raise GoldenPackError("golden run destination parent must already exist")

    fixture = _mapping(manifest.get("fixture"), "fixture")
    fixture_root = _resolve_fixture_root(fixture.get("source_root"))
    destination.mkdir()
    try:
        shutil.copytree(fixture_root, destination, dirs_exist_ok=True)
        baseline_sha = _tree_digest(destination)
        run_manifest = {
            "schema_version": _SCHEMA_VERSION,
            "task_id": task_id,
            "task_version": task["task_version"],
            "pack_id": manifest["pack_id"],
            "pack_version": manifest["pack_version"],
            "fixture_id": fixture["id"],
            "fixture_version": fixture["version"],
            "baseline_sha256": baseline_sha,
            "allowed_mutations": _safe_scope_patterns(
                _mapping(task["mutation_scope"], "mutation_scope")["allowed"],
                "mutation_scope.allowed",
            ),
            "forbidden_mutations": _safe_scope_patterns(
                _mapping(task["mutation_scope"], "mutation_scope")["forbidden"],
                "mutation_scope.forbidden",
            ),
            "expected_cleanup": task["expected_cleanup"],
        }
        (destination / ".golden-run.json").write_text(
            json.dumps(run_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except (OSError, GoldenPackError) as exc:
        try:
            shutil.rmtree(destination)
        except OSError as cleanup_exc:
            raise GoldenPackError(
                f"golden materialization failed and owned destination cleanup failed: {cleanup_exc}"
            ) from exc
        if isinstance(exc, GoldenPackError):
            raise
        raise GoldenPackError(f"golden materialization failed: {exc}") from exc
    return {
        "task_id": task_id,
        "destination": str(destination),
        "baseline_sha256": baseline_sha,
        "pack_version": report["pack_version"],
    }
