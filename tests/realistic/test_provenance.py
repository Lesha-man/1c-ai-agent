from __future__ import annotations

import subprocess
from pathlib import Path
from typing import cast

import pytest

from tests.realistic.pack import RealisticPackError, load_tasks
from tests.realistic.provenance import attest_source_checkout

_REVISION = "ed18d14397db05526453acdbfcdc661359c4eb97"
_SOURCE_TREE = "d779930a7f302ca7e70580e0b35228c1b8125647"


def _source_checkout(tmp_path: Path) -> Path:
    checkout = tmp_path / "upstream"
    source = checkout / "src"
    source.mkdir(parents=True)
    (checkout / "LICENSE").write_text("MIT License\n", encoding="utf-8")
    contents: dict[str, list[str]] = {}
    for task in load_tasks():
        target = cast(str, task["target_path"])
        mutation = cast(dict[str, object], task["mutation"])
        contents.setdefault(target, []).append(cast(str, mutation["before"]))
    for relative, needles in contents.items():
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        body = "\n".join(needles) + "\n"
        if relative == "Configuration.xml":
            body = "<Configuration><Name>Gitter</Name>\n" + body + "</Configuration>\n"
        path.write_text(body, encoding="utf-8")
    return checkout


def _runner(
    command: tuple[str, ...],
    cwd: Path,
) -> subprocess.CompletedProcess[str]:
    del cwd
    if command == ("git", "rev-parse", "HEAD"):
        return subprocess.CompletedProcess(command, 0, _REVISION + "\n", "")
    if command == ("git", "rev-parse", "HEAD:src"):
        return subprocess.CompletedProcess(command, 0, _SOURCE_TREE + "\n", "")
    if command == ("git", "status", "--porcelain=v1", "--untracked-files=all"):
        return subprocess.CompletedProcess(command, 0, "", "")
    raise AssertionError(command)


def test_attest_source_checkout_binds_revision_tree_and_clean_status(tmp_path: Path) -> None:
    checkout = _source_checkout(tmp_path)
    source = attest_source_checkout(checkout, process_runner=_runner)
    assert source == (checkout / "src").resolve()


def test_attest_source_checkout_rejects_wrong_subtree(tmp_path: Path) -> None:
    checkout = _source_checkout(tmp_path)

    def wrong_tree(
        command: tuple[str, ...],
        cwd: Path,
    ) -> subprocess.CompletedProcess[str]:
        result = _runner(command, cwd)
        if command == ("git", "rev-parse", "HEAD:src"):
            return subprocess.CompletedProcess(command, 0, "0" * 40 + "\n", "")
        return result

    with pytest.raises(RealisticPackError, match="subtree"):
        attest_source_checkout(checkout, process_runner=wrong_tree)


def test_attest_source_checkout_rejects_dirty_source(tmp_path: Path) -> None:
    checkout = _source_checkout(tmp_path)

    def dirty(
        command: tuple[str, ...],
        cwd: Path,
    ) -> subprocess.CompletedProcess[str]:
        result = _runner(command, cwd)
        if command[1] == "status":
            return subprocess.CompletedProcess(command, 0, " M src/Configuration.xml\n", "")
        return result

    with pytest.raises(RealisticPackError, match="clean"):
        attest_source_checkout(checkout, process_runner=dirty)
