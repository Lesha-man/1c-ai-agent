from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from agent.runtime import RuntimeRunResult
from agent.state import TaskState
from integrations.local_runtime import _attach_documentation_report
from integrations.runtime_documentation import RuntimeDocumentationService
from tests.test_runtime_documentation import FakeProvider

NOW = "2026-08-19T00:00:00Z"


def _session(service: RuntimeDocumentationService, task_dir: Path) -> Any:
    return SimpleNamespace(
        runner=SimpleNamespace(
            _planner=SimpleNamespace(_documentation=service),
        ),
        paths=SimpleNamespace(task_dir=task_dir),
    )


def test_corrupt_documentation_cache_does_not_break_final_report(tmp_path: Path) -> None:
    task_dir = tmp_path / "task"
    evidence_dir = task_dir / "evidence"
    evidence_dir.mkdir(parents=True)
    (evidence_dir / "official-documentation.json").write_text("{invalid", encoding="utf-8")
    service = RuntimeDocumentationService(
        task_dir=task_dir,
        onec_executable=tmp_path / "1cv8.exe",
        provider=FakeProvider(),
        version_resolver=lambda _: "8.3.27",
    )
    state = TaskState.create(task_id="report-cache", goal="g", created_at=NOW)
    payload: dict[str, object] = {}

    _attach_documentation_report(
        payload,
        cast(Any, _session(service, task_dir)),
        RuntimeRunResult(state, "blocked by corrupt documentation state", runtime_blocked=True),
    )

    documentation = cast(dict[str, object], payload["official_documentation"])
    assert documentation["reporting_error"] == (
        "persisted official documentation telemetry is unavailable or invalid"
    )
    assert documentation["evidence"] == []


def test_corrupt_repair_sidecar_does_not_break_final_report(tmp_path: Path) -> None:
    task_dir = tmp_path / "task"
    evidence_dir = task_dir / "evidence"
    evidence_dir.mkdir(parents=True)
    (evidence_dir / "official-documentation-repair.json").write_text(
        "{invalid",
        encoding="utf-8",
    )
    service = RuntimeDocumentationService(
        task_dir=task_dir,
        onec_executable=tmp_path / "1cv8.exe",
        provider=FakeProvider(),
        version_resolver=lambda _: "8.3.27",
    )
    state = TaskState.create(task_id="report-repair", goal="g", created_at=NOW)
    payload: dict[str, object] = {}

    _attach_documentation_report(
        payload,
        cast(Any, _session(service, task_dir)),
        RuntimeRunResult(state, "blocked by corrupt repair state", runtime_blocked=True),
    )

    documentation = cast(dict[str, object], payload["official_documentation"])
    repair = cast(dict[str, object], documentation["repair"])
    assert repair["reporting_error"] == (
        "persisted repair documentation telemetry is unavailable or invalid"
    )
    assert documentation["evidence"] == []
