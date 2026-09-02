from __future__ import annotations

import json

from agent import _planner_context
from agent._planner_context import build_planner_request
from agent._planner_types import PlannerBudget
from tests.test_planner import _bundle, _cap, _state, _tools
from tools.onec import CapabilityManifest, CapabilityName, MutationEffect


def test_planner_capability_contract_preserves_runtime_mutation_effects() -> None:
    manifest = CapabilityManifest(
        (
            _cap(CapabilityName.DUMP_OBJECTS, MutationEffect.WORKSPACE),
            _cap(CapabilityName.LOAD_CHANGES, MutationEffect.INFOBASE),
            _cap(CapabilityName.CHECK_CONFIGURATION, MutationEffect.READ_ONLY),
            _cap(CapabilityName.UPDATE_DATABASE, MutationEffect.INFOBASE),
        )
    )

    payload = json.loads(_planner_context._capability_contract_context(manifest))
    capabilities = {item["name"]: item for item in payload["capabilities"]}

    assert capabilities["dump_objects"]["mutation_effect"] == "workspace"
    assert capabilities["load_changes"]["mutation_effect"] == "infobase"
    assert capabilities["check_configuration"]["mutation_effect"] == "read_only"
    assert capabilities["update_database"]["mutation_effect"] == "infobase"


def test_planner_request_surfaces_runtime_capability_mutation_contract() -> None:
    state = _state()
    tools, _ = _tools()

    request = build_planner_request(
        state=state,
        discovery=_bundle(state),
        tools=tools,
        follow_up=(),
        turn=1,
        budget=PlannerBudget(),
    )

    contract = next(
        segment
        for segment in request.segments
        if segment.segment_id == "planner-capability-contract"
    )
    payload = json.loads(contract.content)
    capabilities = {item["name"]: item for item in payload["capabilities"]}

    assert capabilities["write_text"]["available"] is True
    assert capabilities["write_text"]["mutation_effect"] == "workspace"
    assert capabilities["load_changes"]["mutation_effect"] == "infobase"
    assert capabilities["check_configuration"]["mutation_effect"] == "read_only"

    policy = next(
        segment for segment in request.segments if segment.segment_id == "planner-policy"
    )
    assert "planner-capability-contract" in policy.content
    assert "mutates=true if and only if" in policy.content
    assert "do not infer mutation behavior from capability names" in policy.content
