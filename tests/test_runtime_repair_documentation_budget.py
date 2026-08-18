from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from agent._planner_documentation import (
    PlannerDocumentationOperation,
    PlannerDocumentationRequest,
    documentation_state_evidence,
)
from agent.verifier import (
    CriterionVerificationResult,
    VerificationOutcome,
    VerificationReport,
)
from integrations.runtime_repair_documentation import RuntimeRepairDocumentation
from tests.executor_test_support import NOW, _state_and_plan
from tests.test_runtime_documentation import FakeProvider, _service, _snippet
from tools.onec import OperationControls


@pytest.mark.asyncio
async def test_repair_context_fits_planner_evidence_plus_three_new_snippets(
    tmp_path: Path,
) -> None:
    provider = FakeProvider(snippets=(_snippet("planner evidence"),))
    service = _service(tmp_path, provider)
    planner_result = await service.lookup(
        PlannerDocumentationRequest(
            PlannerDocumentationOperation.SEARCH,
            "planner needs platform semantics",
            query="planner platform semantics",
        ),
        OperationControls(),
    )
    evidence = documentation_state_evidence(planner_result.snippets, recorded_at=NOW)[0]
    state, plan = _state_and_plan()
    state = state.add_evidence(evidence, updated_at=NOW)
    plan = replace(plan, provenance_ids=(*plan.provenance_ids, evidence.evidence_id))

    provider.snippets = (
        replace(
            _snippet("repair evidence one"),
            canonical_locator="https://1c-dn.com/library/repair-one/",
        ),
        replace(
            _snippet("repair evidence two"),
            canonical_locator="https://1c-dn.com/library/repair-two/",
        ),
        replace(
            _snippet("repair evidence three"),
            canonical_locator="https://1c-dn.com/library/repair-three/",
        ),
    )
    report = VerificationReport(
        state,
        (
            CriterionVerificationResult(
                "criterion-repair",
                1,
                VerificationOutcome.FAILED,
                (),
                "1C runtime method not found in server context",
            ),
        ),
        False,
        "repair-needs-additional-docs",
    )
    repair = RuntimeRepairDocumentation(service, task_dir=tmp_path / "task")

    context = await repair.prepare_repair(
        state,
        plan,
        report,
        OperationControls(),
        max_chars=8_000,
    )

    assert context.blocked_reason is None
    assert len(context.evidence_ids) == 4
    assert evidence.evidence_id in context.evidence_ids
    assert len(provider.searches) == 2


@pytest.mark.asyncio
async def test_repair_context_can_restore_all_six_planner_documentation_snippets(
    tmp_path: Path,
) -> None:
    provider = FakeProvider(
        snippets=tuple(_snippet(f"planner evidence {index}") for index in range(6))
    )
    service = _service(tmp_path, provider)
    planner_result = await service.lookup(
        PlannerDocumentationRequest(
            PlannerDocumentationOperation.SEARCH,
            "planner needs several exact platform sections",
            query="planner platform semantics",
        ),
        OperationControls(),
    )
    evidence = documentation_state_evidence(planner_result.snippets, recorded_at=NOW)
    state, plan = _state_and_plan()
    for item in evidence:
        state = state.add_evidence(item, updated_at=NOW)
    plan = replace(
        plan,
        provenance_ids=(*plan.provenance_ids, *(item.evidence_id for item in evidence)),
    )
    repair = RuntimeRepairDocumentation(service, task_dir=tmp_path / "task")
    report = VerificationReport(
        state,
        (
            CriterionVerificationResult(
                "criterion-repair",
                1,
                VerificationOutcome.FAILED,
                (),
                "generated source assertion mismatch",
            ),
        ),
        False,
        "repair-reuses-six-planner-docs",
    )

    context = await repair.prepare_repair(
        state,
        plan,
        report,
        OperationControls(),
        max_chars=8_000,
    )

    assert context.blocked_reason is None
    assert len(context.evidence_ids) == 6
    assert set(context.evidence_ids) == {item.evidence_id for item in evidence}
    assert len(provider.searches) == 1
