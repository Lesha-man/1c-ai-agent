from __future__ import annotations

import pytest

from agent._planner_documentation import DocumentationDependencyError
from agent._planner_types import PlanningDecision
from agent.planner import Planner
from agent.state import BlockerKind
from integrations.llm import ScriptedModel
from tests.test_planner import NOW, _bundle, _state, _tools
from tests.test_planner_documentation import FakeDocumentation
from tools.onec_docs import DocumentationResult, DocumentationStatus


@pytest.mark.asyncio
async def test_planner_version_dependency_is_not_misclassified_as_safety() -> None:
    state = _state()
    tools, raw = _tools()
    docs = FakeDocumentation(
        DocumentationResult(
            DocumentationStatus.NO_RESULT,
            "8.3.27",
            message="unused because cached() fails first",
        ),
        cache_error=DocumentationDependencyError("configured platform version is unavailable"),
    )
    model = ScriptedModel(())

    result = await Planner(model, tools, documentation=docs).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.BLOCKED
    assert result.state.blocker is not None
    assert result.state.blocker.kind is BlockerKind.EXTERNAL_DEPENDENCY
    assert raw.mutations == []
    assert model.received_requests == ()
