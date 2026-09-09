from __future__ import annotations

import json
from copy import deepcopy
from typing import cast

import pytest

from agent._planner_parse import parse_planning_output
from agent._planner_types import PlannerValidationError
from tests.test_planner import _bundle, _plan, _state, _tools


def test_parser_rejects_required_static_without_assertion_provider() -> None:
    state = _state("Formatting only: normalize whitespace in the discovered module")
    tools, _ = _tools()
    payload = deepcopy(_plan(state))
    plan = cast(dict[str, object], payload["plan"])
    verifications = cast(list[dict[str, object]], plan["verification_steps"])
    criteria = cast(list[dict[str, object]], plan["acceptance_criteria"])
    verifications[0]["kind"] = "static"
    verifications[0]["capability"] = "check_configuration"
    verifications[0].pop("acceptance", None)
    criteria[0]["verification_kind"] = "static"

    manifest = tools.capabilities()
    available = frozenset(item.name for item in manifest.capabilities if item.available)
    effects = {item.name: item.mutation_effect for item in manifest.capabilities}

    with pytest.raises(PlannerValidationError, match="application-owned deterministic assertion"):
        parse_planning_output(
            json.dumps(payload),
            state=state,
            discovery=_bundle(state),
            available_capabilities=available,
            capability_effects=effects,
            follow_up_evidence={},
            initial_evidence_ids=frozenset({"evidence-1"}),
        )
