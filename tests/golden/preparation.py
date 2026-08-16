from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from integrations.cc_1c_skills import PINNED_REVISION
from integrations.cc_1c_skills.catalog import REVISION_MARKER

from .pack import GoldenPackError

_FORM_TASK_ID = "form-simple-control"
_RUN_MANIFEST = ".golden-run.json"
_FORM_SCRIPT = Path(".claude/skills/form-add/scripts/form-add.py")
_FORM_PATH = Path("Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml")
_OBJECT_PATH = Path("Catalogs/GoldenItem.xml")
_PREPARATION_TIMEOUT_SECONDS = 120.0
_REPARSE_POINT = 0x400

ProcessRunner = Callable[[tuple[str, ...], Path, float], tuple[int, str]]


def prepare_materialized_task(
    task_id: str,
    destination: Path,
    *,
    skills_root: Path,
    python_executable: Path,
    process_runner: ProcessRunner | None = None,
) -> dict[str, object]:
    """Prepare only harness-owned baseline state before the product task starts."""

    root = _real_directory(destination, "materialized Golden task")
    manifest_path = root / _RUN_MANIFEST
    manifest = _load_run_manifest(manifest_path, task_id)
    preparation: dict[str, object] = {"kind": "none"}

    if task_id == _FORM_TASK_ID:
        skills = _real_directory(skills_root, "cc-1c-skills root")
        _require_pinned_revision(skills)
        executable = Path(python_executable)
        if not _regular_file(executable):
            raise GoldenPackError("benchmark Python executable is unavailable")
        script = skills / _FORM_SCRIPT
        if not _regular_file(script):
            raise GoldenPackError("pinned form-add script is unavailable")
        object_path = root / _OBJECT_PATH
        if not _regular_file(object_path):
            raise GoldenPackError("GoldenItem metadata source is unavailable")
        form_path = root / _FORM_PATH
        if form_path.exists() or form_path.is_symlink():
            raise GoldenPackError("form benchmark baseline must not already contain ItemForm")
        command = (
            str(executable),
            str(script),
            "-ObjectPath",
            str(object_path),
            "-FormName",
            "ItemForm",
            "-Synonym",
            "Golden item",
            "-Purpose",
            "Object",
            "-SetDefault",
        )
        runner = process_runner or _run_process
        code, diagnostic = runner(command, root, _PREPARATION_TIMEOUT_SECONDS)
        if code != 0:
            detail = " ".join(diagnostic.split())[:1024]
            raise GoldenPackError(
                "pinned form-add failed while preparing the benchmark baseline"
                + (f": {detail}" if detail else "")
            )
        if not _regular_file(form_path):
            raise GoldenPackError("pinned form-add did not create the expected ItemForm")
        preparation = {
            "kind": "pinned-form-add",
            "skills_revision": PINNED_REVISION,
            "form": _FORM_PATH.as_posix(),
        }

    baseline_sha256 = _prepared_tree_digest(root)
    manifest["baseline_sha256"] = baseline_sha256
    manifest["benchmark_preparation"] = preparation
    _atomic_json(manifest_path, manifest)
    return {
        "task_id": task_id,
        "baseline_sha256": baseline_sha256,
        "preparation": preparation,
    }


def _run_process(command: tuple[str, ...], cwd: Path, timeout: float) -> tuple[int, str]:
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GoldenPackError("cannot execute pinned form-add baseline preparation") from exc
    diagnostic = "\n".join(value for value in (completed.stdout, completed.stderr) if value)
    return completed.returncode, diagnostic


def _load_run_manifest(path: Path, task_id: str) -> dict[str, Any]:
    if not _regular_file(path):
        raise GoldenPackError("materialized Golden task has no run manifest")
    try:
        value: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GoldenPackError("materialized Golden run manifest is invalid") from exc
    if not isinstance(value, dict):
        raise GoldenPackError("materialized Golden run manifest must be an object")
    manifest = cast(dict[str, Any], value)
    if manifest.get("task_id") != task_id:
        raise GoldenPackError("materialized Golden task identity mismatch")
    return manifest


def _require_pinned_revision(skills_root: Path) -> None:
    marker = skills_root / REVISION_MARKER
    if not _regular_file(marker):
        raise GoldenPackError("cc-1c-skills revision marker is unavailable")
    try:
        revision = marker.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError) as exc:
        raise GoldenPackError("cc-1c-skills revision marker is unreadable") from exc
    if revision != PINNED_REVISION:
        raise GoldenPackError(
            "benchmark form preparation requires the pinned cc-1c-skills revision"
        )


def _prepared_tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    files: list[Path] = []
    for path in root.rglob("*"):
        relative_path = path.relative_to(root)
        if relative_path.as_posix() == _RUN_MANIFEST:
            continue
        if _is_link_or_reparse(path):
            raise GoldenPackError(
                f"prepared Golden baseline contains a link: {relative_path}"
            )
        if path.is_file():
            files.append(path)
    for path in sorted(files, key=lambda item: item.relative_to(root).as_posix()):
        relative_bytes = path.relative_to(root).as_posix().encode("utf-8")
        data = path.read_bytes()
        digest.update(len(relative_bytes).to_bytes(8, "big"))
        digest.update(relative_bytes)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def _real_directory(path: Path, label: str) -> Path:
    original = Path(path)
    try:
        info = original.lstat()
    except OSError as exc:
        raise GoldenPackError(f"{label} must be an existing directory") from exc
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
        or (hasattr(original, "is_junction") and original.is_junction())
    ):
        raise GoldenPackError(f"{label} must be a real directory")
    return Path(os.path.abspath(original))


def _regular_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
        and not (hasattr(path, "is_junction") and path.is_junction())
    )


def _is_link_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError as exc:
        raise GoldenPackError("cannot inspect prepared Golden baseline") from exc
    return (
        stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
        or (hasattr(path, "is_junction") and path.is_junction())
    )


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    data = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    temp = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    try:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    except OSError as exc:
        raise GoldenPackError("cannot reseal prepared Golden run manifest") from exc
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


__all__ = ["ProcessRunner", "prepare_materialized_task"]
