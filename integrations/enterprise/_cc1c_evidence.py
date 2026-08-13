from __future__ import annotations

import hashlib
import json
import re
from time import perf_counter

from integrations.cc_1c_skills import PINNED_REVISION
from tools.onec import EvidenceKind, EvidenceRef, MutationState

from ._cc1c_source import Cc1cWebTestSettings
from ._types import EnterpriseBackendResult, EnterpriseOutcome, EnterpriseStepResult
from .scenario import AcceptanceScenario

_MAX_EVIDENCE_BYTES = 1024 * 1024


def result_with_evidence(
    settings: Cc1cWebTestSettings,
    scenario: AcceptanceScenario,
    outcome: EnterpriseOutcome,
    started: float,
    summary: str,
    steps: tuple[EnterpriseStepResult, ...],
    *,
    execution_started: bool,
) -> EnterpriseBackendResult:
    evidence = write_evidence(settings, scenario, outcome, summary, steps)
    return EnterpriseBackendResult(
        outcome=outcome,
        duration_seconds=max(0.0, perf_counter() - started),
        summary=summary,
        steps=steps,
        evidence=(evidence,),
        mutation_state=MutationState.NOT_MUTATED,
        execution_started=execution_started,
    )


def write_evidence(
    settings: Cc1cWebTestSettings,
    scenario: AcceptanceScenario,
    outcome: EnterpriseOutcome,
    summary: str,
    steps: tuple[EnterpriseStepResult, ...],
) -> EvidenceRef:
    settings.evidence_root.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^a-zA-Z0-9._-]+", "-", scenario.scenario_id.value).strip("-")
    safe_id = safe_id or "scenario"
    path = settings.evidence_root / f"enterprise-{settings.run_id}-{safe_id}.json"
    if path.exists() or path.is_symlink():
        raise FileExistsError("Enterprise scenario evidence already exists for this run")
    payload = json.dumps(
        {
            "schema_version": scenario.schema_version,
            "scenario_id": scenario.scenario_id.value,
            "outcome": outcome.value,
            "summary": summary[:2048],
            "cc_1c_skills_revision": PINNED_REVISION,
            "steps": [
                {"step_id": step.step_id, "passed": step.passed, "summary": step.summary}
                for step in steps
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(payload) > _MAX_EVIDENCE_BYTES:
        raise ValueError("Enterprise structured evidence exceeded its size bound")
    path.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    return EvidenceRef(
        evidence_id=f"enterprise:{settings.run_id}:{safe_id}",
        kind=EvidenceKind.TEST_RESULT,
        location=str(path),
        sha256=digest,
        media_type="application/json",
    )
