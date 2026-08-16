from __future__ import annotations

from typing import cast

import pytest

from agent.form_executor import FormExecutor
from tests.executor_test_support import NOW
from tests.test_form_executor import (
    FORM,
    FORM_WS,
    OBJECT,
    REQUEST,
    TARGET,
    FakeFormTools,
    FakePlatformTools,
    FormWorkspace,
    _state_and_plan,
)
from tools.forms import FormTools
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)
from tools.workspace import Workspace, WorkspaceError, WorkspaceErrorKind, WorkspacePath

FORM_TARGET = ConfigurationTarget(TARGET.object_type, TARGET.name, ("Form", REQUEST.form_name))
FORM_SCOPE = OperationScope.partial((ResourceRef.from_target(FORM_TARGET),))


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
    def __init__(
        self,
        workspace: FormWorkspace,
        *,
        parent_materializes_form: bool = True,
        child_materializes_form: bool = True,
    ) -> None:
        super().__init__(workspace)
        self._parent_materializes_form = parent_materializes_form
        self._child_materializes_form = child_materializes_form

    async def dump_objects(
        self,
        targets: tuple[ConfigurationTarget, ...],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        if targets == (FORM_TARGET,):
            del controls
            self.calls.append("dump_objects")
            self.dump_count += 1
            if self._child_materializes_form:
                self.workspace.write_bytes(FORM_WS, self.database_form)
            else:
                self.workspace.delete(FORM_WS)
            return OperationResult(
                CapabilityName.DUMP_OBJECTS,
                OperationStatus.SUCCEEDED,
                0.01,
                scope,
                value=(FORM,),
                affected_resources=scope.resources,
            )

        result = await super().dump_objects(targets, scope, controls)
        if not self._parent_materializes_form:
            self.workspace.delete(FORM_WS)
        return OperationResult(
            result.operation,
            result.status,
            result.duration_seconds,
            result.scope,
            value=(OBJECT,),
            affected_resources=result.affected_resources,
            evidence=result.evidence,
            diagnostics=result.diagnostics,
            failure=result.failure,
        )


@pytest.mark.asyncio
async def test_form_executor_requires_exact_child_dump_when_parent_omits_form_listing() -> None:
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
    assert platform.dump_count == 4
    assert forms.calls == [
        "analyze_form",
        "add_bound_input_field",
        "attest_bound_input_field",
    ]


@pytest.mark.asyncio
async def test_form_executor_falls_back_to_exact_form_target_when_parent_omits_form() -> None:
    workspace = _ContractWorkspace()
    platform = _ParentOnlyDumpListingTools(workspace, parent_materializes_form=False)
    forms = FakeFormTools(workspace)
    state, plan = _state_and_plan()

    result = await FormExecutor(
        cast(FormTools, forms),
        cast(OneCTools, platform),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        attempt_id="form-child-dump-fallback",
        now=NOW,
    )

    assert result.decision.value == "succeeded"
    assert platform.dump_count == 4
    assert platform.loaded_scope == FORM_SCOPE
    assert forms.calls == [
        "analyze_form",
        "add_bound_input_field",
        "attest_bound_input_field",
    ]


@pytest.mark.asyncio
async def test_form_executor_rejects_exact_form_dump_that_does_not_materialize_form() -> None:
    workspace = _ContractWorkspace()
    platform = _ParentOnlyDumpListingTools(
        workspace,
        parent_materializes_form=False,
        child_materializes_form=False,
    )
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
