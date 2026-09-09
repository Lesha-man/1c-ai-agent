from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

from ._cc1c_paths import (
    require_child,
    require_real_directory,
    require_real_file,
    runtime_matches_pinned_source,
)

_TREE_SPECS: tuple[tuple[Path, Path, frozenset[str]], ...] = (
    (Path(".claude/skills/web-test/scripts"), Path("web-test"), frozenset({"node_modules"})),
    (Path(".claude/skills/web-publish/scripts"), Path("web-publish"), frozenset()),
)


def restore_pinned_runtime_state(runtime_root: Path, cc_skills_root: Path) -> bool:
    """Return mutable web runtime scripts to the exact pinned source state.

    Bootstrap-owned dependencies such as ``node_modules`` stay in place, while generated or
    mutated files in the pinned script trees are removed/restored before the runtime is reused.
    """

    try:
        for source_relative, runtime_relative, preserved_directories in _TREE_SPECS:
            source = cc_skills_root / source_relative
            runtime = runtime_root / runtime_relative
            require_real_directory(source, "pinned runtime source")
            require_real_directory(runtime, "run-owned runtime tree")
            source_files = _collect_files(source, frozenset())
            runtime_files = _collect_files(runtime, preserved_directories)

            for relative, path in runtime_files.items():
                if relative in source_files:
                    continue
                require_real_file(path, "generated runtime file")
                path.unlink()

            for relative, source_path in source_files.items():
                require_real_file(source_path, "pinned runtime source file")
                destination = runtime / Path(relative)
                destination.parent.mkdir(parents=True, exist_ok=True)
                require_child(destination, runtime, "runtime restore target")
                if destination.exists() or destination.is_symlink():
                    require_real_file(destination, "runtime restore target")
                _replace_file(destination, source_path.read_bytes())

        return runtime_matches_pinned_source(cc_skills_root, runtime_root)
    except (OSError, ValueError):
        return False


def _collect_files(root: Path, excluded_directories: frozenset[str]) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for current, directory_names, file_names in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        require_real_directory(current_path, "runtime tree directory")
        kept_directories: list[str] = []
        for name in directory_names:
            if name in excluded_directories:
                continue
            child = current_path / name
            require_real_directory(child, "runtime tree directory")
            kept_directories.append(name)
        directory_names[:] = kept_directories
        for name in file_names:
            path = current_path / name
            require_real_file(path, "runtime tree file")
            relative = path.relative_to(root).as_posix()
            files[relative] = path
    return files


def _replace_file(path: Path, content: bytes) -> None:
    temporary = path.with_name(f".{path.name}.restore-{uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


__all__ = ["restore_pinned_runtime_state"]
