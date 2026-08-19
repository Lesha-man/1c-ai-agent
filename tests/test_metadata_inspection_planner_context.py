from __future__ import annotations

from typing import cast

from agent._planner_context import build_planner_request
from agent._planner_types import PlanStep, PlanStepKind, PlannerBudget
from agent.discovery import DISCOVERY_SCHEMA_VERSION, DiscoveryBundle
from agent.state import TaskState
from tools.onec import (
    Capability,
    CapabilityManifest,
    CapabilityName,
    MutationEffect,
    OneCTools,
)

NOW = "2026-08-19T00:00:00Z"


class _Tools:
    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            tuple(
                _capability(name)
                for name in (
                    CapabilityName.SEARCH_CODE,
                    CapabilityName.READ_TEXT,
                    CapabilityName.INSPECT_METADATA,
                )
            )
        )


def _capability(name: CapabilityName) -> Capability:
    return Capability(
        name,
        True,
        MutationEffect.READ_ONLY,
        True,
        False,
        True,
    )


def _bundle(goal: str) -> DiscoveryBundle:
    return DiscoveryBundle(
        DISCOVERY_SCHEMA_VERSION,
        goal,
        ("Prices",),
        (),
        (),
        (),
        (),
        ("register structure is unresolved",),
        0,
        0,
        False,
        (),
    )


def test_planner_context_exposes_bounded_metadata_inspection_follow_up() -> None:
    state = TaskState.create(
        task_id="task-inspect-planner",
        goal="Set Price for Nomenclature in Prices",
        created_at=NOW,
    )

    request = build_planner_request(
        state=state,
        discovery=_bundle(state.goal),
        tools=cast(OneCTools, _Tools()),
        follow_up=(),
        turn=1,
        budget=PlannerBudget(),
    )

    assert {item.name for item in request.tools} == {
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
        CapabilityName.INSPECT_METADATA,
    }
    policy = next(
        item.content for item in request.segments if item.segment_id == "planner-policy"
    )
    assert "inspect_metadata" in policy
    assert "do not invent it" in policy
    assert all("mcp" not in item.name.value.casefold() for item in request.tools)


def test_durable_discovery_step_accepts_metadata_inspection_as_read_only() -> None:
    step = PlanStep(
        "inspect-prices",
        PlanStepKind.DISCOVERY,
        "Inspect the exact register structure before implementation.",
        ("prices",),
        (CapabilityName.INSPECT_METADATA,),
        (),
        False,
    )

    assert step.capabilities == (CapabilityName.INSPECT_METADATA,)
    assert not step.mutates
