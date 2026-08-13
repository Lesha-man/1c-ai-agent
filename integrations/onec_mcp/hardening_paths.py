from __future__ import annotations

import os
import stat
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

from tools.onec import OperationScope, ResourceKind, SourcePath

from .adapter import OneCMcpSettings
from .bootstrap import OneCMcpBootstrapError, _validate_materialization

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def dotenv_ancestor_reason(upstream_root: Path) -> str | None:
    package_dirs = (
        upstream_root / "packages/mcp-1c-files",
        upstream_root / "packages/mcp-1c-dump",
        upstream_root / "packages/mcp-1c-load",
    )
    candidates = {
        upstream_root / ".env",
        *(directory / ".env" for directory in package_dirs),
        *(parent / ".env" for parent in upstream_root.parents),
    }
    if any(path.exists() or path.is_symlink() for path in candidates):
        return "pinned MCP runtime is unsafe because dotenv discovery can reach a .env file"
    return None


def runtime_materialization_reason(root: Path) -> str | None:
    try:
        _validate_materialization(root)
    except OneCMcpBootstrapError as exc:
        return f"pinned MCP runtime validation failed: {exc}"
    return None


def mutation_path_reason(settings: OneCMcpSettings, *, require_database: bool) -> str | None:
    for label, path, expected_directory in (
        ("workspace", settings.workspace_root, True),
        ("1C executable", settings.onec_executable, False),
        ("disposable TEST infobase", settings.disposable_test_infobase, True),
    ):
        if path is None:
            continue
        if _path_has_link_or_reparse_component(path):
            return f"configured {label} must not contain links or reparse points"
        if path.exists():
            try:
                info = path.lstat()
            except OSError:
                return f"configured {label} cannot be inspected"
            expected = (
                _is_real_directory_info(info) if expected_directory else _is_real_file_info(info)
            )
            if not expected:
                kind = "directory" if expected_directory else "file"
                return f"configured {label} is not a real {kind}"

    infobase = settings.disposable_test_infobase
    if infobase is None:
        return None
    database = infobase / "1Cv8.1CD"
    if database.exists() or database.is_symlink():
        if _path_has_link_or_reparse_component(database):
            return "disposable TEST 1Cv8.1CD must not contain links or reparse points"
        try:
            if not _is_real_file_info(database.lstat()):
                return "disposable TEST 1Cv8.1CD must be a real file"
        except OSError:
            return "disposable TEST 1Cv8.1CD cannot be inspected"
    elif require_database:
        return "disposable TEST infobase is missing 1Cv8.1CD"
    return None


def load_paths_reason(
    workspace: Path,
    paths: Sequence[SourcePath],
    scope: OperationScope,
) -> str | None:
    references = tuple(
        resource.identifier
        for resource in scope.resources
        if resource.kind is ResourceKind.METADATA_OBJECT
    )
    if not references or len(references) != len(scope.resources):
        return "load scope must enumerate only metadata objects"
    covered: set[str] = set()
    for source_path in paths:
        if not _is_real_workspace_file(workspace, source_path):
            return "every requested load path must be an existing real workspace file"
        owners = {
            reference for reference in references if _path_matches_object(source_path, reference)
        }
        if not owners:
            return "every requested load path must correspond to a scoped metadata object"
        covered.update(owners)
    if covered != set(references):
        return "every scoped metadata object must be represented by a requested load path"
    return None


def _path_has_link_or_reparse_component(path: Path) -> bool:
    absolute = Path(os.path.abspath(path))
    current = Path(absolute.anchor)
    parts = absolute.parts[1:] if absolute.anchor else absolute.parts
    for part in parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        ):
            return True
    return False


def _is_real_file_info(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    )


def _is_real_directory_info(info: os.stat_result) -> bool:
    return (
        stat.S_ISDIR(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    )


def _is_real_workspace_file(workspace: Path, source_path: SourcePath) -> bool:
    if _path_has_link_or_reparse_component(workspace):
        return False
    current = workspace
    try:
        info = current.lstat()
    except OSError:
        return False
    if not _is_real_directory_info(info):
        return False
    parts = PurePosixPath(source_path.value).parts
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except OSError:
            return False
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        ):
            return False
        if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            return False
    return _is_real_file_info(info)


def _path_matches_object(source_path: SourcePath, reference: str) -> bool:
    segments = reference.split(".")
    if len(segments) < 2:
        return False
    object_type, name = segments[:2]
    parts = PurePosixPath(source_path.value).parts
    if object_type.casefold() == "configuration":
        return source_path.value.casefold() == "configuration.xml" or (
            bool(parts) and parts[0].casefold() == "ext"
        )
    if len(parts) < 2 or not parts[0].casefold().startswith(object_type.casefold()):
        return False
    if parts[1].casefold() not in {name.casefold(), f"{name}.xml".casefold()}:
        return False
    cursor = 2
    for child_segment in segments[2:]:
        needle = child_segment.casefold()
        while cursor < len(parts):
            candidate = parts[cursor].casefold()
            stem = PurePosixPath(parts[cursor]).stem.casefold()
            cursor += 1
            if candidate.startswith(needle) or stem == needle:
                break
        else:
            return False
    return True
