from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from os import stat_result
from pathlib import Path
from typing import Any

_MIN_TASKS = 5
_MAX_TASKS = 10
_TASK_ATTEMPTS = 3
_TASK_SECONDS = 600.0
_COPY_TIMEOUT_SECONDS = 120.0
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
_CONTENT = re.compile(r"(?is)<(?P<tag>(?:[A-Za-z_][\w.-]*:)?content)>(?P<value>[^<]+)</(?P=tag)>")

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


@dataclass(frozen=True, slots=True)
class _TreeFile:
    relative: str
    path: Path
    size: int


@dataclass(frozen=True, slots=True)
class PrivateSourceIndex:
    """One validated immutable view of the trusted realistic source for this run."""

    root: Path
    files: tuple[_TreeFile, ...]
    modules: tuple[tuple[str, str], ...]
    metadata: tuple[tuple[str, str], ...]


def prepare_source(source_root: Path) -> PrivateSourceIndex:
    """Validate and index the private source with one filesystem traversal."""

    root = _real_directory(source_root, "private realistic source")
    files = _walk_real_files(root, "private realistic source")
    _validate_base_configuration(root, files)

    modules: list[tuple[str, str]] = []
    metadata: list[tuple[str, str]] = []
    for entry in files:
        relative = entry.relative
        if relative.endswith(".bsl"):
            try:
                text = _read_source_text(entry.path)
            except (OSError, UnicodeError):
                continue
            if text.strip():
                modules.append((relative, text))
            continue
        if (
            relative.endswith(".xml")
            and relative != "Configuration.xml"
            and "/Forms/" not in f"/{relative}"
        ):
            try:
                text = _read_source_text(entry.path)
            except (OSError, UnicodeError):
                continue
            if "<Synonym" in text:
                metadata.append((relative, text))

    return PrivateSourceIndex(
        root=root,
        files=files,
        modules=tuple(modules),
        metadata=tuple(metadata),
    )


def validate_source_root(source_root: Path) -> Path:
    root = _real_directory(source_root, "private realistic source")
    files = _walk_real_files(root, "private realistic source")
    _validate_base_configuration(root, files)
    return root


def snapshot_tree(
    root: Path | PrivateSourceIndex,
    *,
    content_paths: Iterable[str] = (),
) -> dict[str, str]:
    """Snapshot shape in one traversal, or reuse a validated immutable source index."""

    if isinstance(root, PrivateSourceIndex):
        files = root.files
    else:
        source = _real_directory(root, "snapshot root")
        files = _walk_real_files(source, "snapshot root")

    hashed = frozenset(content_paths)
    result: dict[str, str] = {}
    for entry in files:
        try:
            if entry.relative in hashed:
                data = entry.path.read_bytes()
                if len(data) != entry.size:
                    raise RealisticTaskPackError(
                        f"realistic source file changed during snapshot: {entry.relative}"
                    )
                digest = hashlib.sha256(data).hexdigest()
                result[entry.relative] = f"sha256:{digest}|size:{entry.size}"
            else:
                result[entry.relative] = f"size:{entry.size}"
        except OSError as exc:
            raise RealisticTaskPackError(
                f"cannot snapshot realistic source file: {entry.relative}"
            ) from exc
    if not result:
        raise RealisticTaskPackError("private realistic source tree is empty")
    missing_hashed = hashed - result.keys()
    if missing_hashed:
        raise RealisticTaskPackError("content-hashed realistic source target is missing")
    return result


def compare_snapshot(expected: Mapping[str, str], root: Path) -> TreeComparison:
    actual = snapshot_tree(root, content_paths=_hashed_snapshot_paths(expected))
    expected_keys = set(expected)
    actual_keys = set(actual)
    shared = expected_keys & actual_keys
    return TreeComparison(
        changed=tuple(sorted(path for path in shared if expected[path] != actual[path])),
        missing=tuple(sorted(expected_keys - actual_keys)),
        unexpected=tuple(sorted(actual_keys - expected_keys)),
    )


def derive_tasks(source_root: Path | PrivateSourceIndex) -> tuple[dict[str, Any], ...]:
    source = prepare_source(source_root) if isinstance(source_root, Path) else source_root
    modules = source.modules
    metadata = source.metadata
    tasks: list[dict[str, Any]] = []

    localized = _localized_bug_task(modules)
    if localized is not None:
        tasks.append(localized)

    business = _business_rule_task(modules, avoid=_targets(tasks))
    if business is not None:
        tasks.append(business)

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
        "form",
        "metadata",
        "ambiguous-target",
    }
    if len(tasks) < _MIN_TASKS or not required.issubset(families):
        missing = ", ".join(sorted(required - families)) or "task-count"
        raise RealisticTaskPackError(
            "private configuration does not expose enough benchmark breadth; missing: " + missing
        )
    if len(tasks) > _MAX_TASKS:
        raise RealisticTaskPackError("derived realistic task set exceeds the 10-task bound")
    return tuple(tasks)


def materialize_seeded_task(
    source_root: Path | PrivateSourceIndex,
    task: Mapping[str, Any],
    destination: Path,
) -> str:
    source = (
        source_root.root
        if isinstance(source_root, PrivateSourceIndex)
        else validate_source_root(source_root)
    )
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
        _copy_tree_fast(source, destination)
        destination_target = destination / target_relative
        seeded = destination_target.read_bytes()
        if seeded != data:
            raise RealisticTaskPackError("run-owned task copy differs from trusted source target")
        mutated = seeded.replace(before_bytes, after.encode("utf-8"), 1)
        destination_target.write_bytes(mutated)
        return _content_snapshot_value(mutated)
    except RealisticTaskPackError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise RealisticTaskPackError("cannot materialize private realistic task") from exc


def _copy_tree_fast(source: Path, destination: Path) -> None:
    robocopy = shutil.which("robocopy") if os.name == "nt" else None
    if robocopy is None:
        shutil.copytree(source, destination, symlinks=False)
        return
    result = subprocess.run(
        (
            robocopy,
            str(source),
            str(destination),
            "/E",
            "/COPY:DAT",
            "/DCOPY:DAT",
            "/R:1",
            "/W:1",
            "/MT:16",
            "/NFL",
            "/NDL",
            "/NJH",
            "/NJS",
            "/NP",
        ),
        check=False,
        capture_output=True,
        text=True,
        timeout=_COPY_TIMEOUT_SECONDS,
    )
    if result.returncode > 7:
        raise OSError(f"robocopy failed with exit code {result.returncode}")


def _content_snapshot_value(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}|size:{len(data)}"


def _hashed_snapshot_paths(snapshot: Mapping[str, str]) -> frozenset[str]:
    return frozenset(path for path, value in snapshot.items() if value.startswith("sha256:"))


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
                after = before[:-1] + ' [BenchmarkBroken]"'
                return _task(
                    "rt-01-localized",
                    "localized-bug",
                    (
                        "В одном локализованном пользовательском тексте появился служебный "
                        "суффикс `[BenchmarkBroken]`. Уберите только этот суффикс и сохраните "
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
            if line.lstrip().startswith("//"):
                continue
            folded = line.casefold()
            if ("если " not in folded and "if " not in folded) or (
                "тогда" not in folded and "then" not in folded
            ):
                continue
            match = re.search(r"(?<![<>=])([<>])(?![=>])", line)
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
                    f"Граничная бизнес-проверка{hint} должна срабатывать при {direction} "
                    "порога, но оператор сравнения был развёрнут. Восстановите правильное "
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
            f"{request_prefix} Повреждённая точка входа: `{match.group('name')}`.",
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
                    "У синонима одного объекта метаданных появился служебный суффикс "
                    "`[BenchmarkBroken]`. Восстановите исходный синоним, не меняя системное "
                    "имя и остальные свойства объекта."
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
        ordered = sorted(
            matches,
            key=lambda item: (item[0] in avoid, item[0], item[2].start()),
        )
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
                "реализации исправны. Найдите повреждённую реализацию по контексту и уберите "
                "только ошибочный ранний выход."
            ),
            path,
            before,
            after,
        )
    return None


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
        "budget": {
            "max_attempts": _TASK_ATTEMPTS,
            "max_seconds": _TASK_SECONDS,
        },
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
        raise RealisticTaskPackError(f"mutation {name} must be a non-empty string")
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
        raise RealisticTaskPackError(f"{label} must be a real file")


def _walk_real_files(root: Path, label: str) -> tuple[_TreeFile, ...]:
    pending = [root]
    result: list[_TreeFile] = []
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as iterator:
                entries = tuple(iterator)
        except OSError as exc:
            raise RealisticTaskPackError(f"{label} entry is unreadable") from exc
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise RealisticTaskPackError(f"{label} entry is unreadable") from exc
            if stat.S_ISLNK(info.st_mode) or _is_reparse(info):
                raise RealisticTaskPackError(f"{label} must not contain links")
            path = Path(entry.path)
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                result.append(
                    _TreeFile(
                        path.relative_to(root).as_posix(),
                        path,
                        int(info.st_size),
                    )
                )
            else:
                raise RealisticTaskPackError(f"{label} contains a non-file entry")
    return tuple(sorted(result, key=lambda item: item.relative))


def _validate_base_configuration(root: Path, files: tuple[_TreeFile, ...]) -> None:
    config = next((entry for entry in files if entry.relative == "Configuration.xml"), None)
    if config is None:
        raise RealisticTaskPackError(
            "private realistic source is not a hierarchical 1C configuration dump"
        )
    try:
        text = _read_source_text(config.path)
    except (OSError, UnicodeError) as exc:
        raise RealisticTaskPackError("private Configuration.xml is unreadable") from exc
    if (
        "<ConfigurationExtensionPurpose>" in text
        or "<ObjectBelonging>Adopted</ObjectBelonging>" in text
    ):
        raise RealisticTaskPackError(
            "private realistic source must be a base configuration, not an extension"
        )


def _is_reparse(info: stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


__all__ = [
    "BENCHMARK_ID",
    "BENCHMARK_VERSION",
    "PERFORMANCE_CLIFFS",
    "PrivateSourceIndex",
    "RealisticTaskPackError",
    "TreeComparison",
    "compare_snapshot",
    "derive_tasks",
    "materialize_seeded_task",
    "prepare_source",
    "snapshot_tree",
    "validate_source_root",
]
