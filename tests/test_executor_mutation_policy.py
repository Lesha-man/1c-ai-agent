from __future__ import annotations

import pytest

from agent.executor import ExecutionDecision
from tests.executor_test_support import FakeTools, FakeWorkspace, _execute


@pytest.mark.asyncio
async def test_code_executor_records_actual_mutation_classification_before_check() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)

    result = await _execute(tools, workspace)

    assert result.decision is ExecutionDecision.SUCCEEDED
    classifications = [
        item for item in result.state.evidence if item.source == "mutation.classification"
    ]
    assert len(classifications) == 1
    assert "class=code-only" in classifications[0].summary
    assert "database_update_required=no" in classifications[0].summary
    assert tools.calls == ["write_text", "load_changes", "check_configuration"]
