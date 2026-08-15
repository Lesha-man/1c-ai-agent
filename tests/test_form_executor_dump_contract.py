from __future__ import annotations

from dataclasses import replace
from typing import cast

import pytest

from agent.form_executor import FormExecutor
from tests.executor_test_support import NOW
from tests.test_form_executor import (
    FORM_WS,
    OBJECT,
    FakeFormTools,
    FakePlatformTools,
    FormWorkspace,
    _state_and_plan,
)
from tools.forms import FormTools
from tools.onec import (
    ConfigurationTarget,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    SourcePath,
)
from tools.workspace import Workspace, WorkspaceError, WorkspaceErrorKind, WorkspacePath


class _ContractWorkspace(FormWorkspace):
    def read_bytes(self, path: WorkspacePath) -> bytes:
        try:
            return super().read_bytes(path)
        except KeyError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.READ_FAILED,
                f"missing workspace path: {path.value}",
            ) from exc


class _ParentOnlyDumpListingTools(FakePlatformTools):
    def __init__(self, workspace: FormWorkspace, *, materialize_form: bool = True) -> None:
        super().__init__(workspace)
        self._materialize_form = materialize_form

    async def dump_objects(
        self,
        targets: tuple[ConfigurationTarget, ...],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        result = await super().dump_objects(targets, scope, controls)
        if not self._materialize_form:
            self.workspace.delete(FORM_WS)
        return replace(result, value=(OBJECT,))


@pytest.mark.asyncio
async def test_form_executor_accepts_parent_only_dump_listing_when_form_is_materialized() -> None:
    workspace = FormWorkspace()
    platform = _ParentOnlyDumpListingTools(workspace)
    forms = FakeFormTools(workspace)
    state, plan = _state_and_plan()

    result = await FormExecutor(
        cast(FormTools, forms),
        cast(OneCTools, platform),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        attempt_id="form-parent-only-dump",
        now=NOW,
    )

    assert result.decision.value == "succeeded"
    assert platform.dump_count == 2
    assert forms.calls == [
        "analyze_form",
        "add_bound_input_field",
        "attest_bound_input_field",
    ]


@pytest.mark.asyncio
async def test_form_executor_rejects_parent_dump_that_does_not_materialize_form() -> None:
    workspace = _ContractWorkspace()
    platform = _ParentOnlyDumpListingTools(workspace, materialize_form=False)
    forms = FakeFormTools(workspace)
    state, plan = _state_and_plan()

    result = await FormExecutor(
        cast(FormTools, forms),
        cast(OneCTools, platform),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        attempt_id="form-missing-dump",
        now=NOW,
    )

    assert result.decision.value == "blocked"
    assert "targeted dump did not materialize" in result.reason
    assert forms.calls == []
