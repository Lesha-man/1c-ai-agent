from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn, cast

import pytest

from agent.report import FinalReport
from agent.runtime import RuntimeRunResult
from agent.runtime_store import TaskRunStore
from agent.state import TaskState
from integrations import local_runtime
from integrations.local_runtime import LocalRuntimeError, _DirectLocalRuntimeSession
from integrations.local_runtime_base import LocalRuntimeSession, LocalSessionFinalization
from integrations.local_runtime_config import LocalTaskPaths
from integrations.resumable_workspace import ResumableFilesystemWorkspace

NOW = "2026-08-30T11:10:00Z"
SOURCE_PATH = "CommonModules/Calculation/Ext/Module.bsl"


class _TrapStore:
    def load_manifest(self) -> NoReturn:
        raise AssertionError("direct facade must not reload the manifest after base finalize")


class _TrapWorkspace:
    def diff(self, *_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("direct facade must not perform a second workspace diff")


def _base_report() -> FinalReport:
    return FinalReport(
        {
            "attempts": [],
            "diff": {
                "base_snapshot": "a" * 64,
                "truncated": False,
                "stats": [
                    {
                        "path": SOURCE_PATH,
                        "kind": "modified",
                        "added_lines": 1,
                        "removed_lines": 1,
                        "before_size": 10,
                        "after_size": 11,
                    }
                ],
            },
        }
    )


def test_direct_finalize_reuses_authoritative_base_report_diff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_report = _base_report()
    base_path = tmp_path / "base-final-report.json"

    def base_finalize(
        _self: LocalRuntimeSession,
        _result: RuntimeRunResult,
    ) -> LocalSessionFinalization:
        return LocalSessionFinalization(base_report, base_path)

    monkeypatch.setattr(LocalRuntimeSession, "finalize", base_finalize)
    monkeypatch.setattr(local_runtime, "_attach_model_profile_report", lambda *_args: None)
    monkeypatch.setattr(local_runtime, "_attach_documentation_report", lambda *_args: None)
    monkeypatch.setattr(local_runtime, "_attach_authoring_reference_report", lambda *_args: None)
    monkeypatch.setattr(
        local_runtime,
        "persist_final_report",
        lambda task_dir, _report: Path(task_dir) / "final-report.json",
    )

    session = object.__new__(_DirectLocalRuntimeSession)
    session.store = cast(TaskRunStore, _TrapStore())
    session.workspace = cast(ResumableFilesystemWorkspace, _TrapWorkspace())
    session.paths = cast(LocalTaskPaths, SimpleNamespace(task_dir=tmp_path))
    session.models = None
    state = TaskState.create(task_id="task-finalize", goal="test", created_at=NOW)

    finalized = session.finalize(RuntimeRunResult(state, "complete"))

    payload = finalized.report.to_dict()
    assert payload["diff"] == base_report.to_dict()["diff"]
    scopes = payload["diff_scopes"]
    assert isinstance(scopes, dict)
    base_scope = scopes["base_configuration"]
    assert isinstance(base_scope, dict)
    assert base_scope == {"changed_files": 1, "paths": [SOURCE_PATH]}


def test_finalized_base_paths_rejects_malformed_diff_payload() -> None:
    with pytest.raises(LocalRuntimeError, match="final report diff stats"):
        local_runtime._finalized_base_paths({"diff": {"stats": [{"kind": "modified"}]}})
