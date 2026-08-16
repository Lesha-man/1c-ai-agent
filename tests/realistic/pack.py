from __future__ import annotations

import hashlib
import json
import math
import shutil
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[2]
DATA_ROOT = Path(__file__).with_name("data")
_SCHEMA_VERSION = 1
_MIN_TASKS = 5
_MAX_TASKS = 10
_REQUIRED_VERIFICATION = frozenset({"pinned-source-exact", "designer"})
_REQUIRED_TASK_KEYS = frozenset(
    {
        "task_id",
        "family",
        "request",
        "target_path",
        "allowed_paths",
        "mutation",
        "budget",
        "verification",
    }
)


class RealisticPackError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class TreeComparison:
    changed: tuple[str, ...]
    missing: tuple[str, ...]
    unexpected: tuple[str, ...]

    @property
    def exact(self) -> bool:
        return not (self.changed or self.missing or self.unexpected)


def _load_json(name: str) -> dict[str, Any]:
    try:
        value = json.loads((DATA_ROOT / name).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RealisticPackError(f"cannot read realistic benchmark data {name}: {exc}") from exc
    if not isinstance(value, dict):
        raise RealisticPackError(f"{name} must contain a JSON object")
    return cast(dict[str, Any], value)


def load_manifest() -> dict[str, Any]:
    return _load_json("manifest.json")


def load_tasks() -> tuple[dict[str, Any], ...]:
    document = _load_json("tasks.json")
    if document.get("schema_version") != _SCHEMA_VERSION:
        raise RealisticPackError("unsupported tasks.json schema_version")
    raw = document.get("tasks")
    if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
        raise RealisticPackError("tasks.json tasks must be an array of objects")
    return tuple(cast(dict[str, Any], item) for item in raw)


def validate_pack() -> dict[str, object]:
    manifest = load_manifest()
    if manifest.get("schema_version") != _SCHEMA_VERSION:
        raise RealisticPackError("unsupported manifest schema_version")
    source = _mapping(manifest.get("source"), "source")
    _string(source.get("repository"), "source.repository")
    revision = _git_sha(source.get("revision"), "source.revision")
    source_tree = _git_sha(source.get("source_tree"), "source.source_tree")
    safe_relative_path(source.get("source_subdir"), "source.source_subdir")
    safe_relative_path(source.get("license_path"), "source.license_path")
    _string(source.get("configuration_name"), "source.configuration_name")
    _string(source.get("configuration_version"), "source.configuration_version")
    if _string(source.get("license"), "source.license") != "MIT":
        raise RealisticPackError("realistic source must retain its declared MIT license")
    if source.get("contains_business_data") is not False:
        raise RealisticPackError("realistic source must explicitly declare no business data")
    _string(manifest.get("platform_version"), "platform_version")

    tasks = load_tasks()
    if not _MIN_TASKS <= len(tasks) <= _MAX_TASKS:
        raise RealisticPackError(f"realistic benchmark requires {_MIN_TASKS}..{_MAX_TASKS} tasks")
    if manifest.get("task_count") != len(tasks):
        raise RealisticPackError("manifest task_count disagrees with tasks.json")
    required_families = frozenset(
        _strings(manifest.get("required_families"), "required_families")
    )
    seen_ids: set[str] = set()
    seen_families: set[str] = set()
    for task in tasks:
        _validate_task(task)
        task_id = _string(task.get("task_id"), "task.task_id")
        if task_id in seen_ids:
            raise RealisticPackError(f"duplicate realistic task_id: {task_id}")
        seen_ids.add(task_id)
        seen_families.add(_string(task.get("family"), f"task {task_id}.family"))
    missing_families = required_families - seen_families
    if missing_families:
        raise RealisticPackError(
            "realistic task set misses required families: " + ", ".join(sorted(missing_families))
        )

    cliffs = _mapping(manifest.get("performance_cliffs"), "performance_cliffs")
    for name in (
        "full_configuration_round_trips",
        "discovery_candidate_count",
        "discovery_context_bytes",
    ):
        _positive_number(cliffs.get(name), f"performance_cliffs.{name}", integer=True)
    for name in ("designer_seconds", "enterprise_seconds"):
        _positive_number(cliffs.get(name), f"performance_cliffs.{name}")
    return {
        "benchmark_id": _string(manifest.get("benchmark_id"), "benchmark_id"),
        "benchmark_version": _string(manifest.get("benchmark_version"), "benchmark_version"),
        "task_count": len(tasks),
        "source_revision": revision,
        "source_tree": source_tree,
        "families": tuple(sorted(seen_families)),
    }


def _validate_task(task: Mapping[str, Any]) -> None:
    if set(task) != _REQUIRED_TASK_KEYS:
        missing = sorted(_REQUIRED_TASK_KEYS - set(task))
        extra = sorted(set(task) - _REQUIRED_TASK_KEYS)
        raise RealisticPackError(f"task keys mismatch: missing={missing}, extra={extra}")
    task_id = _string(task.get("task_id"), "task.task_id")
    _string(task.get("family"), f"task {task_id}.family")
    _string(task.get("request"), f"task {task_id}.request")
    target = safe_relative_path(task.get("target_path"), f"task {task_id}.target_path")
    allowed = tuple(
        safe_relative_path(item, f"task {task_id}.allowed_paths")
        for item in _strings(task.get("allowed_paths"), f"task {task_id}.allowed_paths")
    )
    if target not in allowed:
        raise RealisticPackError(f"task {task_id} target_path must be allowed")

    mutation = _mapping(task.get("mutation"), f"task {task_id}.mutation")
    if set(mutation) != {"before", "after"}:
        raise RealisticPackError(f"task {task_id}.mutation must contain only before/after")
    before = _string(mutation.get("before"), f"task {task_id}.mutation.before")
    after = _string(mutation.get("after"), f"task {task_id}.mutation.after")
    if before == after:
        raise RealisticPackError(f"task {task_id} mutation must change content")

    budget = _mapping(task.get("budget"), f"task {task_id}.budget")
    if set(budget) != {"max_attempts", "max_seconds"}:
        raise RealisticPackError(f"task {task_id}.budget must contain max_attempts/max_seconds")
    attempts = _positive_number(
        budget.get("max_attempts"),
        f"task {task_id}.budget.max_attempts",
        integer=True,
    )
    if cast(int, attempts) > 10:
        raise RealisticPackError(f"task {task_id}.budget.max_attempts cannot exceed 10")
    seconds = _positive_number(budget.get("max_seconds"), f"task {task_id}.budget.max_seconds")
    if float(seconds) > 3600.0:
        raise RealisticPackError(f"task {task_id}.budget.max_seconds cannot exceed 3600")

    verification = frozenset(
        _strings(task.get("verification"), f"task {task_id}.verification")
    )
    if verification != _REQUIRED_VERIFICATION:
        raise RealisticPackError(
            f"task {task_id} must use pinned-source-exact and designer verification"
        )


def validate_source_checkout(checkout_root: Path) -> Path:
    validate_pack()
    source = _mapping(load_manifest().get("source"), "source")
    checkout = _real_directory(checkout_root, "source checkout")
    license_path = checkout / safe_relative_path(
        source.get("license_path"), "source.license_path"
    )
    if not license_path.is_file() or license_path.is_symlink():
        raise RealisticPackError("pinned realistic source license is missing")
    try:
        license_text = license_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise RealisticPackError("pinned realistic source license is unreadable") from exc
    if "MIT License" not in license_text:
        raise RealisticPackError(
            "pinned realistic source no longer contains the expected MIT license"
        )

    source_root = checkout / safe_relative_path(
        source.get("source_subdir"), "source.source_subdir"
    )
    source_root = _real_directory(source_root, "configuration source root")
    config = source_root / "Configuration.xml"
    if not config.is_file() or config.is_symlink():
        raise RealisticPackError("realistic source is not a Designer hierarchical export")
    try:
        text = config.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise RealisticPackError("realistic Configuration.xml is unreadable") from exc
    if (
        "<ConfigurationExtensionPurpose>" in text
        or "<ObjectBelonging>Adopted</ObjectBelonging>" in text
    ):
        raise RealisticPackError(
            "realistic source must be a standalone configuration, not an extension"
        )
    expected_name = _string(source.get("configuration_name"), "source.configuration_name")
    if f"<Name>{expected_name}</Name>" not in text:
        raise RealisticPackError("realistic source configuration name disagrees with the manifest")

    _assert_no_links(source_root)
    for task in load_tasks():
        _validate_seed_against_source(source_root, task)
    return source_root


def snapshot_tree(root: Path) -> dict[str, str]:
    root = _real_directory(root, "snapshot root")
    _assert_no_links(root)
    result: dict[str, str] = {}
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        relative = path.relative_to(root).as_posix()
        try:
            result[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            raise RealisticPackError(f"cannot hash realistic source file: {relative}") from exc
    if not result:
        raise RealisticPackError("realistic source tree is empty")
    return result


def compare_snapshot(expected: Mapping[str, str], root: Path) -> TreeComparison:
    actual = snapshot_tree(root)
    expected_keys = set(expected)
    actual_keys = set(actual)
    shared = expected_keys & actual_keys
    return TreeComparison(
        changed=tuple(sorted(path for path in shared if expected[path] != actual[path])),
        missing=tuple(sorted(expected_keys - actual_keys)),
        unexpected=tuple(sorted(actual_keys - expected_keys)),
    )


def materialize_seeded_task(
    source_root: Path,
    task: Mapping[str, Any],
    destination: Path,
) -> None:
    _validate_task(task)
    source = _real_directory(source_root, "configuration source root")
    _validate_seed_against_source(source, task)
    if destination.exists() or destination.is_symlink():
        raise RealisticPackError("task destination must not already exist")
    try:
        shutil.copytree(source, destination, symlinks=False)
    except OSError as exc:
        raise RealisticPackError("cannot materialize realistic task source") from exc
    apply_seed_mutation(destination, task)


def apply_seed_mutation(workspace_root: Path, task: Mapping[str, Any]) -> None:
    task_id = _string(task.get("task_id"), "task.task_id")
    target = workspace_root / safe_relative_path(
        task.get("target_path"), f"task {task_id}.target_path"
    )
    mutation = _mapping(task.get("mutation"), f"task {task_id}.mutation")
    before = _string(mutation.get("before"), f"task {task_id}.mutation.before").encode("utf-8")
    after = _string(mutation.get("after"), f"task {task_id}.mutation.after").encode("utf-8")
    try:
        data = target.read_bytes()
    except OSError as exc:
        raise RealisticPackError(f"task {task_id} target is unreadable") from exc
    if data.count(before) != 1:
        raise RealisticPackError(f"task {task_id} seed no longer matches exactly once")
    try:
        target.write_bytes(data.replace(before, after, 1))
    except OSError as exc:
        raise RealisticPackError(f"task {task_id} seed could not be written") from exc


def task_by_id(task_id: str) -> dict[str, Any]:
    matches = tuple(task for task in load_tasks() if task.get("task_id") == task_id)
    if len(matches) != 1:
        raise RealisticPackError(f"unknown or duplicate realistic task_id: {task_id}")
    return matches[0]


def safe_relative_path(value: object, label: str) -> str:
    text = _string(value, label)
    if "\\" in text or "\x00" in text or any(char in text for char in "*?[]"):
        raise RealisticPackError(f"{label} must be a normalized portable relative path")
    path = PurePosixPath(text)
    if (
        path.is_absolute()
        or path.as_posix() != text
        or any(part in {"", ".", ".."} or ":" in part for part in path.parts)
    ):
        raise RealisticPackError(f"{label} must be a normalized portable relative path")
    return text


def _validate_seed_against_source(source_root: Path, task: Mapping[str, Any]) -> None:
    task_id = _string(task.get("task_id"), "task.task_id")
    target = source_root / safe_relative_path(
        task.get("target_path"), f"task {task_id}.target_path"
    )
    if not target.is_file() or target.is_symlink():
        raise RealisticPackError(f"task {task_id} target is missing from pinned source")
    mutation = _mapping(task.get("mutation"), f"task {task_id}.mutation")
    needle = _string(mutation.get("before"), f"task {task_id}.mutation.before").encode("utf-8")
    try:
        count = target.read_bytes().count(needle)
    except OSError as exc:
        raise RealisticPackError(f"task {task_id} target is unreadable") from exc
    if count != 1:
        raise RealisticPackError(
            f"task {task_id} seed must match pinned source exactly once; found {count}"
        )


def _real_directory(path: Path, label: str) -> Path:
    try:
        resolved = path.resolve(strict=True)
        info = path.lstat()
    except OSError as exc:
        raise RealisticPackError(f"{label} is unavailable: {path}") from exc
    if path.is_symlink() or not stat.S_ISDIR(info.st_mode):
        raise RealisticPackError(f"{label} must be a real directory")
    return resolved


def _assert_no_links(root: Path) -> None:
    for path in root.rglob("*"):
        try:
            info = path.lstat()
        except OSError as exc:
            raise RealisticPackError(f"realistic source entry is unreadable: {path}") from exc
        is_reparse = bool(getattr(info, "st_file_attributes", 0) & 0x400)
        if path.is_symlink() or is_reparse:
            raise RealisticPackError(
                f"realistic source must not contain links/reparse points: {path.relative_to(root)}"
            )


def _mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RealisticPackError(f"{label} must be an object")
    return cast(dict[str, Any], value)


def _string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RealisticPackError(f"{label} must be a non-empty string")
    return value.strip()


def _strings(value: object, label: str) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or not value
        or any(not isinstance(item, str) or not item.strip() for item in value)
    ):
        raise RealisticPackError(f"{label} must be a non-empty string array")
    return tuple(cast(str, item).strip() for item in value)


def _git_sha(value: object, label: str) -> str:
    text = _string(value, label)
    if len(text) != 40 or any(char not in "0123456789abcdef" for char in text):
        raise RealisticPackError(f"{label} must be a pinned lowercase Git SHA")
    return text


def _positive_number(
    value: object,
    label: str,
    *,
    integer: bool = False,
) -> float | int:
    if isinstance(value, bool):
        raise RealisticPackError(f"{label} must be positive")
    if integer:
        if not isinstance(value, int) or value <= 0:
            raise RealisticPackError(f"{label} must be a positive integer")
        return value
    if (
        not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) <= 0
    ):
        raise RealisticPackError(f"{label} must be a positive finite number")
    return float(value)


__all__ = [
    "DATA_ROOT",
    "ROOT",
    "RealisticPackError",
    "TreeComparison",
    "apply_seed_mutation",
    "compare_snapshot",
    "load_manifest",
    "load_tasks",
    "materialize_seeded_task",
    "safe_relative_path",
    "snapshot_tree",
    "task_by_id",
    "validate_pack",
    "validate_source_checkout",
]
