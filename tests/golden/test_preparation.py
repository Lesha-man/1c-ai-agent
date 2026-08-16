from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from integrations.cc_1c_skills import PINNED_REVISION
from integrations.cc_1c_skills.catalog import REVISION_MARKER
from tests.golden.pack import GoldenPackError, materialize_task
from tests.golden.preparation import prepare_materialized_task


def _fake_skills(root: Path) -> Path:
    script = root / ".claude/skills/form-add/scripts/form-add.py"
    script.parent.mkdir(parents=True)
    script.write_text("# pinned test script\n", encoding="utf-8")
    (root / REVISION_MARKER).write_text(PINNED_REVISION + "\n", encoding="ascii")
    return root


def test_form_preparation_uses_pinned_tool_and_reseals_baseline(tmp_path: Path) -> None:
    destination = tmp_path / "form-task"
    materialize_task("form-simple-control", destination)
    skills = _fake_skills(tmp_path / "skills")
    before = json.loads((destination / ".golden-run.json").read_text(encoding="utf-8"))
    calls: list[tuple[str, ...]] = []

    def runner(command: tuple[str, ...], cwd: Path, timeout: float) -> tuple[int, str]:
        calls.append(command)
        assert cwd == destination
        assert timeout == 120.0
        form = destination / "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml"
        form.parent.mkdir(parents=True)
        form.write_text("<Form><ChildItems/></Form>\n", encoding="utf-8")
        return 0, "created"

    result = prepare_materialized_task(
        "form-simple-control",
        destination,
        skills_root=skills,
        python_executable=Path(sys.executable),
        process_runner=runner,
    )
    after = json.loads((destination / ".golden-run.json").read_text(encoding="utf-8"))

    assert len(calls) == 1
    assert "-SetDefault" in calls[0]
    assert before["baseline_sha256"] != after["baseline_sha256"]
    assert result["baseline_sha256"] == after["baseline_sha256"]
    assert after["benchmark_preparation"] == {
        "form": "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml",
        "kind": "pinned-form-add",
        "skills_revision": PINNED_REVISION,
    }


def test_non_form_preparation_never_invokes_external_tool(tmp_path: Path) -> None:
    destination = tmp_path / "code-task"
    materialize_task("code-business-rule", destination)
    skills = _fake_skills(tmp_path / "skills")

    def forbidden_runner(
        command: tuple[str, ...], cwd: Path, timeout: float
    ) -> tuple[int, str]:
        del command, cwd, timeout
        raise AssertionError("non-form preparation must not execute form-add")

    result = prepare_materialized_task(
        "code-business-rule",
        destination,
        skills_root=skills,
        python_executable=Path(sys.executable),
        process_runner=forbidden_runner,
    )

    assert result["preparation"] == {"kind": "none"}


def test_form_preparation_rejects_non_pinned_skills(tmp_path: Path) -> None:
    destination = tmp_path / "form-task"
    materialize_task("form-simple-control", destination)
    skills = _fake_skills(tmp_path / "skills")
    (skills / REVISION_MARKER).write_text("0" * 40 + "\n", encoding="ascii")

    with pytest.raises(GoldenPackError, match="pinned cc-1c-skills revision"):
        prepare_materialized_task(
            "form-simple-control",
            destination,
            skills_root=skills,
            python_executable=Path(sys.executable),
        )
