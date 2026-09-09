from __future__ import annotations

from typing import NoReturn, cast

import pytest

from agent.runtime import RuntimeRunResult
from agent.runtime_store import TaskRunStore
from agent.state import TaskState
from integrations import local_runtime_extension_mode as extension_runtime
from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCError
from integrations.local_runtime_base import LocalRuntimeError
from integrations.resumable_workspace import ResumableFilesystemWorkspace

NOW = "2026-08-31T12:00:00Z"


class _FailingValidationEnvironment:
    def validate_immutable_sources(self) -> NoReturn:
        raise DisposableOneCError("simulated immutable source drift")


class _TrapStore:
    def load_manifest(self) -> NoReturn:
        raise AssertionError(
            "scoped finalize must validate immutable sources before manifest access"
        )


class _TrapScopedWorkspace:
    def diff_with_scope_summary(self, *_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError(
            "scoped finalize must validate immutable sources before workspace diff"
        )


def test_scoped_finalize_revalidates_extensions_before_diff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(extension_runtime, "ScopedRuntimeWorkspace", _TrapScopedWorkspace)
    session = object.__new__(extension_runtime.LocalRuntimeSession)
    session.environment = cast(DisposableOneCEnvironment, _FailingValidationEnvironment())
    session.store = cast(TaskRunStore, _TrapStore())
    session.workspace = cast(ResumableFilesystemWorkspace, _TrapScopedWorkspace())
    state = TaskState.create(task_id="task-scoped-finalize", goal="test", created_at=NOW)

    with pytest.raises(LocalRuntimeError, match="before final report"):
        session.finalize(RuntimeRunResult(state, "complete"))
