from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from agent._planner_documentation import DocumentationDependencyError
from integrations.runtime_documentation import RuntimeDocumentationService
from integrations.runtime_repair_documentation import RuntimeRepairDocumentation
from tests.executor_test_support import _state_and_plan
from tests.test_runtime_repair_documentation import _report
from tools.onec import OperationControls


class DependencyDocumentation:
    async def cached(self, controls: OperationControls) -> tuple[object, ...]:
        del controls
        raise DocumentationDependencyError("configured platform version is unavailable")


@pytest.mark.asyncio
async def test_repair_version_dependency_is_not_misclassified_as_safety(tmp_path: Path) -> None:
    state, plan = _state_and_plan()
    repair = RuntimeRepairDocumentation(
        cast(RuntimeDocumentationService, DependencyDocumentation()),
        task_dir=tmp_path / "task",
    )

    context = await repair.prepare_repair(
        state,
        plan,
        _report(state, "platform method not found in server context"),
        OperationControls(),
        max_chars=8_000,
    )

    assert context.blocked_reason is not None
    assert context.external_dependency
