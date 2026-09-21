from __future__ import annotations

import hashlib
import json
import re
import stat
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from integrations.cc_1c_skills import PINNED_REVISION
from tools.onec import Diagnostic, EvidenceKind, EvidenceRef, MutationState

from ._cc1c_source import Cc1cWebTestSettings
from ._types import EnterpriseBackendResult, EnterpriseOutcome, EnterpriseStepResult
from .scenario import (
    ACCEPTANCE_MUTATING_KINDS,
    AcceptanceMutationMode,
    AcceptanceScenario,
)

_MAX_EVIDENCE_BYTES = 1024 * 1024
_MAX_SCREENSHOT_BYTES = 8 * 1024 * 1024
_REPARSE_POINT = 0x400


def result_with_evidence(
    settings: Cc1cWebTestSettings,
    scenario: AcceptanceScenario,
    outcome: EnterpriseOutcome,
    started: float,
    summary: str,
    steps: tuple[EnterpriseStepResult, ...],
    *,
    execution_started: bool,
    diagnostics: tuple[Diagnostic, ...] = (),
) -> EnterpriseBackendResult:
    evidence = write_evidence(settings, scenario, outcome, summary, steps)
    return EnterpriseBackendResult(
        outcome=outcome,
        duration_seconds=max(0.0, perf_counter() - started),
        summary=summary,
        steps=steps,
        evidence=(evidence,),
        diagnostics=diagnostics,
        mutation_state=_result_mutation_state(
            scenario,
            outcome,
            steps,
            execution_started=execution_started,
        ),
        execution_started=execution_started,
    )


def _result_mutation_state(
    scenario: AcceptanceScenario,
    outcome: EnterpriseOutcome,
    steps: tuple[EnterpriseStepResult, ...],
    *,
    execution_started: bool,
) -> MutationState:
    if not execution_started or scenario.mutation_mode is AcceptanceMutationMode.READ_ONLY:
        return MutationState.NOT_MUTATED
    if outcome is EnterpriseOutcome.PASSED:
        return MutationState.MUTATED
    if outcome in {EnterpriseOutcome.ASSERTION_FAILED, EnterpriseOutcome.APPLICATION_ERROR}:
        mutating_ids = {
            step.step_id for step in scenario.steps if step.kind in ACCEPTANCE_MUTATING_KINDS
        }
        if all(step.step_id not in mutating_ids for step in steps):
            return MutationState.NOT_MUTATED
    return MutationState.UNKNOWN


def write_evidence(
    settings: Cc1cWebTestSettings,
    scenario: AcceptanceScenario,
    outcome: EnterpriseOutcome,
    summary: str,
    steps: tuple[EnterpriseStepResult, ...],
) -> EvidenceRef:
    payload = json.dumps(
        {
            "schema_version": scenario.schema_version,
            "scenario_id": scenario.scenario_id.value,
            "outcome": outcome.value,
            "summary": summary[:2048],
            "cc_1c_skills_revision": PINNED_REVISION,
            "steps": [
                {
                    "step_id": step.step_id,
                    "passed": step.passed,
                    "summary": step.summary,
                    "observed_value": step.observed_value,
                }
                for step in steps
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(payload) > _MAX_EVIDENCE_BYTES:
        raise ValueError("Enterprise structured evidence exceeded its size bound")
    path, token, scenario_digest = _write_unique(
        settings.evidence_root,
        settings.run_id,
        scenario.scenario_id.value,
        ".json",
        payload,
    )
    digest = hashlib.sha256(payload).hexdigest()
    return EvidenceRef(
        evidence_id=f"enterprise:{settings.run_id}:{scenario_digest}:{token}:result",
        kind=EvidenceKind.TEST_RESULT,
        location=str(path),
        sha256=digest,
        media_type="application/json",
    )


def capture_failure_screenshot(
    settings: Cc1cWebTestSettings,
    scenario: AcceptanceScenario,
) -> EvidenceRef | None:
    source = settings.runtime_root / "web-test" / "error-shot.png"
    try:
        before = source.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISREG(before.st_mode)
        or stat.S_ISLNK(before.st_mode)
        or getattr(before, "st_file_attributes", 0) & _REPARSE_POINT
        or before.st_size > _MAX_SCREENSHOT_BYTES
    ):
        return None
    try:
        data = source.read_bytes()
        after = source.lstat()
    except OSError:
        return None
    if (before.st_dev, before.st_ino, before.st_size) != (
        after.st_dev,
        after.st_ino,
        after.st_size,
    ):
        return None
    path, token, scenario_digest = _write_unique(
        settings.evidence_root,
        settings.run_id,
        scenario.scenario_id.value,
        ".png",
        data,
    )
    return EvidenceRef(
        evidence_id=f"enterprise:{settings.run_id}:{scenario_digest}:{token}:screenshot",
        kind=EvidenceKind.SCREENSHOT,
        location=str(path),
        sha256=hashlib.sha256(data).hexdigest(),
        media_type="image/png",
    )


def _write_unique(
    root: Path,
    run_id: str,
    scenario_id: str,
    suffix: str,
    data: bytes,
) -> tuple[Path, str, str]:
    root.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^a-zA-Z0-9._-]+", "-", scenario_id).strip("-")[:64] or "scenario"
    scenario_digest = hashlib.sha256(scenario_id.encode("utf-8")).hexdigest()[:16]
    for _ in range(8):
        token = uuid4().hex
        path = root / f"enterprise-{run_id}-{safe_id}-{scenario_digest}-{token}{suffix}"
        try:
            with path.open("xb") as stream:
                stream.write(data)
                stream.flush()
        except FileExistsError:
            continue
        return path, token, scenario_digest
    raise FileExistsError("could not allocate unique Enterprise evidence path")
