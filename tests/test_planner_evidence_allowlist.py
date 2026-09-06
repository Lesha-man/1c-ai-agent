from __future__ import annotations

import json

from agent import _planner_context
from agent._planner_context import FollowUpEvidence, _evidence_contract_context
from agent.discovery import DiscoveryProvenance, DiscoverySnippet, DiscoverySourceKind
from tools.onec import ConfigurationTarget, SourcePath


def test_planner_evidence_contract_lists_only_citable_ids_and_refs() -> None:
    snippet = DiscoverySnippet(
        "evidence-1",
        DiscoverySourceKind.SOURCE,
        "bounded source evidence",
        DiscoveryProvenance(
            "fixture",
            "revision-1",
            "Catalogs/Target.xml",
            sha256="a" * 64,
            line_start=1,
            line_end=2,
        ),
        "direct match",
        SourcePath("Catalogs/Target.xml"),
        ConfigurationTarget("Catalog", "Target"),
    )
    follow_up = FollowUpEvidence(
        "followup-call-1",
        '{"evidence_id":"followup-call-1","status":"succeeded"}',
        "inspect_metadata:Catalog.Target:any",
        ("Catalog.Target", "Catalogs/Target.xml"),
    )

    payload = json.loads(_evidence_contract_context((snippet,), (follow_up,)))

    assert payload == {
        "allowed_evidence": [
            {
                "evidence_id": "evidence-1",
                "resource_refs": ["Catalog.Target", "Catalogs/Target.xml"],
            },
            {
                "evidence_id": "followup-call-1",
                "resource_refs": ["Catalog.Target", "Catalogs/Target.xml"],
            },
        ]
    }


def test_planner_policy_requires_verbatim_evidence_allowlist_ids() -> None:
    policy = _planner_context._SYSTEM_POLICY

    assert "planner-evidence-contract.allowed_evidence" in policy
    assert "Copy those evidence_id values verbatim" in policy
    assert "context segment names" in policy
