from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_MIN_TASKS = 5
_MAX_TASKS = 10
_TASK_ATTEMPTS = 3
_TASK_SECONDS = 600.0
_REPARSE_POINT = 0x400
_DECLARATION = re.compile(
    r"(?im)^(?P<indent>[ \t]*)(?P<kind>Процедура|Функция|Procedure|Function)"
    r"[ \t]+(?P<name>[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]*)[ \t]*\("
)
_PROCEDURE_DECLARATION = re.compile(
    r"(?im)^(?P<indent>[ \t]*)(?P<kind>Процедура|Procedure)"
    r"[ \t]+(?P<name>[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]*)[ \t]*\("
)
_STRING_LITERAL = re.compile(r'"(?P<value>(?:""|[^"\r\n]){3,})"')
_SYNONYM = re.compile(r"(?is)<Synonym\b[^>]*>(?P<body>.*?)</Synonym>")
_CONTENT = re.compile(
    r"(?is)<(?P<tag>(?:[A-Za-z_][\w.-]*:)?content)>(?P<value>[^<]+)</(?P=tag)>"
)

BENCHMARK_ID = "realistic-owner-cf"
BENCHMARK_VERSION = "2.0.0"
PERFORMANCE_CLIFFS: dict[str, object] = {
    "full_configuration_round_trips": 1,
    "discovery_candidate_count": 100,
    "discovery_context_bytes": 524288,
    "designer_seconds": 120.0,
    "enterprise_seconds": 120.0,
}


class RealisticTaskPackError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class TreeComparison:
    changed: tuple[str, ...]
    missing: tuple[str, ...]
    unexpected: tuple[str, ...]

    @property
    def exact(self) -> bool:
        return not (self.changed or self.missing or self.unexpected)


def validate_source_root(source_root: Path) -> Path:
    root = _real_directory(source_root, "private realistic source")
    config = root / "Configuration.xml"
    if not config.is_file() or config.is_symlink():
        raise RealisticTaskPackError(
            "private realistic source is not a hierarchical 1C configuration dump"
        )
    _assert_no_links(root)
    try:
        text = _read_source_text(config)
    except (OSError, UnicodeError) as exc:
        raise RealisticTaskPackError("private Configuration.xml is unreadable") from exc
    if (
        "<ConfigurationExtensionPurpose>" in text
        or "<ObjectBelonging>Adopted</ObjectBelonging>" in text
    ):
        raise RealisticTaskPackError(
            "private realistic source must be a base configuration, not an extension"
        )
    return root


def snapshot_tree(root: Path) -> dict[str, str]:
    source = _real_directory(root, "snapshot root")
    _assert_no_links(source)
    result: dict[str, str] = {}
    for path in sorted(item for item in source.rglob("*") if item.is_file()):
        relative = path.relative_to(source).as_posix()
        try:
            result[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            raise RealisticTaskPackError(
                f"cannot hash realistic source file: {relative}"
            ) from exc
    if not result:
        raise RealisticTaskPackError("private realistic source tree is empty")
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


def derive_tasks(source_root: Path) -> tuple[dict[str, Any], ...]:
    root = validate_source_root(source_root)
    modules = _module_texts(root)
    metadata = _metadata_texts(root)
    tasks: list[dict[str, Any]] = []

    localized = _localized_bug_task(modules)
    if localized is not None:
        tasks.append(localized)

    business = _business_rule_task(modules, avoid=_targets(tasks))
    if business is not None:
        tasks.append(business)

    common = _early_return_task(
        modules,
        family="shared-common-module",
        task_id="rt-03-common",
        path_predicate=lambda path: path.startswith("CommonModules/") and path.endswith("/Ext/Module.bsl"),
        request_prefix=(
            "В общей процедуре или функции появился ошибочный ранний выход сразу после "
            "объявления. Восстановите выполнение тела и не меняйте соседние модули."
        ),
    )
    if common is not None:
        tasks.append(common)

    form = _early_return_task(
        modules,
        family="form",
        task_id="rt-04-form",
        path_predicate=lambda path: "/Forms/" in f"/{path}" and path.endswith("Module.bsl"),
        request_prefix=(
            "Один обработчик управляемой формы теперь завершается сразу после входа. "
            "Уберите ошибочный ранний выход, сохранив остальную логику формы."
        ),
    )
    if form is not None:
        tasks.append(form)

    metadata_task = _metadata_task(metadata)
    if metadata_task is not None:
        tasks.append(metadata_task)

    ambiguous = _ambiguous_target_task(modules, avoid=_targets(tasks))
    if ambiguous is not None:
        tasks.append(ambiguous)

    families = {str(task["family"]) for task in tasks}
    required = {
        "localized-bug",
        "business-rule",
        "shared-common-module",
        "form",
        "metadata",
        "ambiguous-target",
    }
    if len(tasks) < _MIN_TASKS or not required.issubset(families):
        missing = ", ".join(sorted(required - families)) or "task-count"
        raise RealisticTaskPackError(
            "private configuration does not expose enough benchmark breadth; missing: "
            + missing
        )
    if len(tasks) > _MAX_TASKS:
        raise RealisticTaskPackError("derived realistic task set exceeds the 10-task bound")
    return tuple(tasks)


def materialize_seeded_task(
    source_root: Path,
    task: Mapping[str, Any],
    destination: Path,
) -> None:
    source = validate_source_root(source_root)
    target_relative = _task_string(task, "target_path")
    mutation = task.get("mutation")
    if not isinstance(mutation, dict):
        raise RealisticTaskPackError("task mutation must be an object")
    before = _mutation_string(mutation, "before")
    after = _mutation_string(mutation, "after")
    if before == after:
        raise RealisticTaskPackError("task mutation must change content")
    target = source / target_relative
    _require_real_file(target, "task target")
    data = target.read_bytes()
    before_bytes = before.encode("utf-8")
    if data.count(before_bytes) != 1:
        raise RealisticTaskPackError("task seed must match private source exactly once")
    if destination.exists() or destination.is_symlink():
        raise RealisticTaskPackError("task destination must not already exist")
    try:
        shutil.copytree(source, destination, symlinks=False)
        destination_target = destination / target_relative
        seeded = destination_target.read_bytes()
        destination_target.write_bytes(seeded.replace(before_bytes, after.encode("utf-8"), 1))
    except OSError as exc:
        raise RealisticTaskPackError("cannot materialize private realistic task") from exc


def _localized_bug_task(
    modules: tuple[tuple[str, str], ...],
) -> dict[str, Any] | None:
    for path, text in modules:
        for line in text.splitlines(keepends=True):
            if line.lstrip().startswith("//"):
                continue
            for match in _STRING_LITERAL.finditer(line):
                value = match.group("value")
                if "BenchmarkBroken" in value or not re.search(r"[А-Яа-яЁё]", value):
                    continue
                before = match.group(0)
                if text.count(before) != 1:
                    continue
                after = before[:-1] + " [BenchmarkBroken]\""
                return _task(
                    "rt-01-localized",
                    "localized-bug",
                    (
                        "В одном локализованном пользовательском тексте появился служебный "
                      "суфФикс �`[BenchmarkBroken]`. Уберите только этот суффикс и сохраните "
                        "исходный текст и поведение модуля."
                    ),
                    path,
                    before,
                    after,
                )
    return None

def _business_rule_task(
    modules: tuple[tuple[str, str], ...],
    *,
    avoid: frozenset[str],
) -> dict[str, Any] | None:
    ordered = tuple(item for item in modules if item[0] not in avoid) + tuple(
        item for item in modules if item[0] in avoid
    )
    for path, text in ordered:
        lines = text.splitlines(keepends=True)
        for index, line in enumerate(lines):
            folded = line.casefold()
            if ("если " not in folded and "if " not in folded) or (
                "тогда" not in folded and "then" not in folded
            ):
                continue
            match = re.search(r"(?<![<>=])([])?![=>])", line)
            if match is None or text.count(line) != 1:
                continue
            original = match.group(1)
            inverted = "<" if original == ">" else ">"
            after = line[: match.start(1)] + inverted + line[match.end(1) :]
            direction = "превышении" if original == ">" else "значении ниже"
            procedure = _nearest_declaration_name(lines, index)
            hint = f" в `{procedure}`" if procedure else ""
            return _task(
                "rt-02-boundary",
                "business-rule",
                (
                    f"Гараничная бизнес-проверка {hint} должна срабатывать при спревышении {direction} "
                    "порога, но оператор сравнения был развёрут. Восстановите правильное "
                    "направление сравнения без побочных изменений."
                ),
                path,
                line,
                after,
            )
    return None

def _early_return_task(
    modules: tuple[tuple[str, str], ...],
    *,
    family: str,
    task_id: str,
    path_predicate: Any,
    request_prefix: str,
) -> dict[str, Any] | None:
    for path, text in modules:
        if not path_predicate(path):
            continue
        match = _PROCEDURE_DECLARATION.search(text)
        if match is None:
            continue
        line_end = _line_end_after(text, match.end())
        before = text[match.start() : line_end]
        if text.count(before) != 1:
            continue
        keyword = match.group("kind").casefold()
        return_keyword = "Return" if keyword == "procedure" else "Возврат"
        newline = "\r\n" if before.endswith("\r\n") else "\n"
        indent = match.group("indent") + "    "
        after = before + indent + return_keyword + ";" + newline
        return _task(
            task_id,
            family,
            f"{request_prefix} Поврежденная точка входа: `{match.group('name')}`.",
            path,
            before,
            after,
        )
    return None

def _metadata_task(
    metadata: tuple[tuple[str, str], ...],
) -> dict[str, Any] | None:
    for path, text in metadata:
        for synonym in _SYNONYM.finditer(text):
            content = _CONTENT.search(synonym.group("body"))
            if content is None:
                continue
            value = content.group("value")
            if not value.strip() or "BenchmarkBroken" in value:
                continue
            before = content.group(0)
            if text.count(before) != 1:
                continue
            after = before.replace(
                value,
                value + " [BenchmarkBroken]",
                1,
            )
            return _task(
                "rt-05-metadata",
                "metadata",
                (
                    "У синонима одного объекта метаданных появился служебный суфФикс "
                    "`[BenchmarkBroken]`. Восстановите исходный синоним, не меняя системное "
                    "имя и остальные свойства обвекта."
                ),
                path,
                before,
                after,
            )
    return None

def _ambiguous_target_task(
    modules: tuple[tuple[str, str], ...],
    *,
    avoid: frozenset[str],
) -> dict[str, Any] | None:
    declarations: dict[str, list[tuple[str, str, re.Match[str]]]] = defaultdict(list)
    for path, text in modules:
        for match in _PROCEDURE_DECLARATION.finditer(text):
            declarations[match.group("name").casefold()].append((path, text, match))
    for matches in declarations.values():
        distinct = {item[0] for item in matches}
        if len(distinct) < 2:
            continue
        ordered = sorted(matches, key=lambda item: (item[0] in avoid, item[0], item[2].start()))
        path, text, match = ordered[0]
        line_end = _line_end_after(text, match.end())
        before = text[match.start() : line_end]
        if text.count(before) != 1:
            continue
        keyword = match.group("kind").casefold()
        return_keyword = "Return" if keyword == "procedure" else "Возврат"
        newline = "\r\n" if before.endswith("\r\n") else "\n"
        indent = match.group("indent") + "    "
        after = before + indent + return_keyword + ";" + newline
        name = match.group("name")
        return _task(
            "rt-06-ambiguous",
            "ambiguous-target",
            (
                f"В конфигурации есть несколько реализаций `{name}`. Одна из них стала "
                "немедленно завершаться сразу после входа, тогда как остальные одноимённые "
                "изменения исправны. Найдите поврежденную реализацию по контексту и уберите "
                "ошибочный ранний выход."
            ),
            path,
            before,
            after,
        )
    return None

def _module_texts(root: Path) -> tuple[tuple[str, str], ...]:
    result: list[tuple[str, str]] = []
    for path in sorted(root.rglob("*.bsl")):
        if not _is_real_file(path):
            raise RealisticTaskPackError("private source module must be a real file")
        try:
            text = _read_source_text(path)
        except (OSError, UnicodeError):
            continue
        if text.strip():
            result.append((path.relative_to(root).as_posix(), text))
    return tuple(result)


def _metadata_texts(root: Path) -> tuple[tuple[str, str], ...]:
    result: list[tuple[str, str]] = []
    for path in sorted(root.rglob("*.xml")):
        relative = path.relative_to(root).as_posix()
        if relative == "Configuration.xml" or "/Forms/" in f"/{relative}":
            continue
        if not _is_real_file(path):
            raise RealisticTaskPackError("private source metadata must be a real file")
        try:
            text = _read_source_text(path)
        except (OSError, UnicodeError):
            continue
        if "<Synonym" in text:
            result.append((relative, text))
    return tuple(result)


def _read_source_text(path: Path) -> str:
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        return stream.read()


def _nearest_declaration_name(lines: list[str], index: int) -> str | None:
    prefix = "".join(lines[: index + 1])
    matches = tuple(_DECLARATION.finditer(prefix))
    return matches[-1].group("name") if matches else None


def _line_end_after(text: str, position: int) -> int:
    newline = text.find("\n", position)
    return len(text) if newline < 0 else newline + 1


def _task(
    task_id: str,
    family: str,
    request: str,
    target_path: str,
    before: str,
    after: str,
) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "family": family,
        "request": request,
        "target_path": target_path,
        "allowed_paths": [target_path],
        "mutation": {"before": before, "after": after},
        "budget": {"max_attempts": _TASK_ATTEMPTS, "max_seconds": _TASK_SECONDS},
    }


def _targets(tasks: list[dict[str, Any]]) -> frozenset[str]:
    return frozenset(str(task["target_path"]) for task in tasks)


def _task_string(task: Mapping[str, Any], name: str) -> str:
    value = task.get(name)
    if not isinstance(value, str) or not value or "\\" in value or value.startswith("/"):
        raise RealisticTaskPackError(f"task {name} must be a normalized relative path/string")
    if name == "target_path":
        parts = value.split("/")
        if any(part in {"", ".", ".."} or ":" in part for part in parts):
            raise RealisticTaskPackError("task target_path is unsafe")
    return value


def _mutation_string(mutation: Mapping[str, Any], name: str) -> str:
    value = mutation.get(name)
    if not isinstance(value, str) or not value:
        raise RealisticTaskPackError(&"mutation {name} must be a non-empty string")
    return value


def _real_directory(path: Path, label: str) -> Path:
    try:
        resolved = path.resolve(strict=True)
        info = path.lstat()
    except OSError as exc:
        raise RealisticTaskPackError(f"{label} is unavailable") from exc
    if not stat.S_ISDIR(info.st_mode) or path.is_symlink() or _is_reparse(info):
        raise RealisticTaskPackError(f"{label} must be a real directory")
    return resolved


def _require_real_file(path: Path, label: str) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise RealisticTaskPackError(f"{label} is unavailable") from exc
    if not stat.S_ISREG(info.st_mode) or path.is_symlink() or _is_reparse(info):
        raise RealisticTaskPackError(&"{llabel} must be a real file")


def _is_real_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and not path.is_symlink() and not _is_reparse(info)


def _assert_no_links(root: Path) -> None:
    for path in root.rglob("*"):
        try:
            info = path.lstat()
        except OSError as exc:
            raise RealisticTaskPackError("private realistic source entry is unreadable") from exc
        if stat.S_ISLNK(info.st_mode) or _is_reparse(info):
            raise RealisticTaskPackError("private realistic source must not contain links")


def _is_reparse(info: stat.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


_BOUND_SOURCE: Path | None = None


def bind_source_root(source_root: Path) -> Path:
    global _BOUND_SOURCE
    _BOUND_SOURCE = validate_source_root(source_root)
    return _BOUND_SOURCE


def load_manifest() -> dict[str, Any]:
    profile = os.environ.get("ONEC_REALISTIC_SOURCE_PROFILE", "").strip()
    cf_sha256 = os.environ.get("ONEC_REALISTIC_CF_SHA256", "").strip().casefold()
    if profile != "owner-real-cf":
        raise RealisticTaskPackError("trusted realistic source profile is unavailable")
    if len(cf_sha256) != 64 or any(
        char not in "0123456789abcdef" for char in cf_sha256
    ):
        raise RealisticTaskPackError("trusted realistic CF SHA-256 is unavailable")
    return {
        "benchmark_id": BENCHMARK_ID,
        "benchmark_version": BENCHMARK_VERSION,
        "platform_version": "8.3.27",
        "performance_cliffs": dict(PERFORMANCE_CLIFFS),
        "source": {
            "repository": profile,
            "revision": cf_sha256,
            "source_tree": cf_sha256,
            "configuration_name": "private-owner-cf",
            "configuration_version": "private",
            "license": "private",
        },
    }


def validate_pack() -> dict[str, object]:
    manifest = load_manifest()
    return {
        "benchmark_id": manifest["benchmark_id"],
        "benchmark_version": manifest["benchmark_version"],
        "task_count": 6,
        "families": (
            "ambiguous-target",
            "business-rule",
            "form",
            "localized-bug",
            "metadata",
            "shared-common-module",
        ),
    }


def load_tasks() -> tuple[dict[str, Any], ...]:
    if _BOUND_SOURCE is None:
        raise RealisticTaskPackError(
            "private realistic source must be attested before tasks are derived"
        )
    return derive_tasks(_BOUND_SOURCE)


RealisticPackError = RealisticTaskPackError

__all__ = [
    "BENCHMARK_ID",
    "BENCHMARK_VERSION",
    "PERFORMANCE_CLIFFS",
    "RealisticTaskPackError",
    "RealisticPackError",
    "bind_source_root",
    "load_manifest",
    "load_tasks",
    "validate_pack",
    "TreeComparison",
    "compare_snapshot",
    "derive_tasks",
    "materialize_seeded_task",
    "snapshot_tree",
    "validate_source_root",
]
