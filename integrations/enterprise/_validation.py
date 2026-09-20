from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from tools.onec import EvidenceKind, EvidenceRef, MutationState

from ._types import EnterpriseBackendResult, EnterpriseOutcome
from .scenario import (
    ACCEPTANCE_MUTATING_KINDS,
    AcceptanceEvidence,
    AcceptanceMutationMode,
    AcceptanceScenario,
)

_MAX_TEST_RESULT_BYTES = 1024 * 1024
_MAX_SCREENSHOT_BYTES = 8 * 1024 * 1024
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_STRUCTURED_RESULT_OUTCOMES = frozenset(
    {
        EnterpriseOutcome.PASSED,
        EnterpriseOutcome.ASSERTION_FAILED,
        EnterpriseOutcome.APPLICATION_ERROR,
    }
)
_SCREENSHOT_FAILURE_OUTCOMES = frozenset(
    {EnterpriseOutcome.ASSERTION_FAILED, EnterpriseOutcome.APPLICATION_ERROR}
)


def validate_backend_result(
    scenario: AcceptanceScenario, result: EnterpriseBackendResult
) -> str | None:
    expected = tuple(step.step_id for step in scenario.steps)
    actual = tuple(step.step_id for step in result.steps)
    if actual != expected[: len(actual)]:
        return "backend step IDs are not an ordered prefix of the scenario"
    if result.outcome is EnterpriseOutcome.PASSED and (
        actual != expected or not all(step.passed for step in result.steps)
    ):
        return "passed backend result does not contain all passing steps"
    if result.outcome is EnterpriseOutcome.ASSERTION_FAILED:
        if not result.steps or result.steps[-1].passed:
            return "assertion failure requires a terminal failed step"
        if any(not step.passed for step in result.steps[:-1]):
            return "assertion failure may contain only one terminal failed step"
    if result.outcome in _STRUCTURED_RESULT_OUTCOMES and not any(
        item.kind is EvidenceKind.TEST_RESULT for item in result.evidence
    ):
        return "executed backend result requires TEST_RESULT evidence"
    if (
        AcceptanceEvidence.SCREENSHOT_ON_FAILURE in scenario.expected_evidence
        and result.outcome in _SCREENSHOT_FAILURE_OUTCOMES
        and not any(item.kind is EvidenceKind.SCREENSHOT for item in result.evidence)
    ):
        return "failure result requires requested SCREENSHOT evidence"
    if scenario.mutation_mode is AcceptanceMutationMode.READ_ONLY and (
        result.mutation_state is not MutationState.NOT_MUTATED
    ):
        return "read-only scenario cannot report mutated or unknown state"
    if (
        scenario.mutation_mode is AcceptanceMutationMode.MAY_COMMIT
        and result.outcome is EnterpriseOutcome.PASSED
        and result.mutation_state is MutationState.UNKNOWN
    ):
        return "passed may-commit scenario cannot report unknown mutation state"
    if (
        scenario.mutation_mode is AcceptanceMutationMode.MAY_COMMIT
        and result.outcome
        in {EnterpriseOutcome.ASSERTION_FAILED, EnterpriseOutcome.APPLICATION_ERROR}
    ):
        mutating_ids = {
            step.step_id for step in scenario.steps if step.kind in ACCEPTANCE_MUTATING_KINDS
        }
        reached_mutating_step = any(step.step_id in mutating_ids for step in result.steps)
        if reached_mutating_step and result.mutation_state is MutationState.NOT_MUTATED:
            return "failed may-commit scenario cannot erase a reached mutating step"
    return None


def validate_evidence(evidence_root: Path, evidence: EvidenceRef) -> EvidenceRef:
    root = Path(os.path.abspath(evidence_root))
    location = Path(os.path.abspath(evidence.location))
    try:
        location.relative_to(root)
    except ValueError as exc:
        raise ValueError("Enterprise evidence escaped evidence_root") from exc
    _require_real_directory(root, "Enterprise evidence_root")
    _require_real_parent_chain(root, location.parent)
    info = location.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("Enterprise evidence must be a regular non-link file")
    limit = (
        _MAX_SCREENSHOT_BYTES
        if evidence.kind is EvidenceKind.SCREENSHOT
        else _MAX_TEST_RESULT_BYTES
    )
    if info.st_size > limit:
        raise ValueError("Enterprise evidence exceeded its size bound")
    data = location.read_bytes()
    current = location.lstat()
    _require_real_parent_chain(root, location.parent)
    if _identity(info) != _identity(current):
        raise ValueError("Enterprise evidence changed identity while reading")
    digest = hashlib.sha256(data).hexdigest()
    if evidence.sha256 is not None and evidence.sha256 != digest:
        raise ValueError("Enterprise evidence digest does not match")
    return EvidenceRef(
        evidence_id=evidence.evidence_id,
        kind=evidence.kind,
        location=str(location),
        sha256=digest,
        media_type=evidence.media_type,
    )


def _require_real_parent_chain(root: Path, parent: Path) -> None:
    current = parent
    while True:
        _require_real_directory(current, "Enterprise evidence directory")
        if current == root:
            return
        if current.parent == current:
            raise ValueError("Enterprise evidence parent chain escaped evidence_root")
        current = current.parent


def _require_real_directory(path: Path, field: str) -> None:
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError(f"{field} must be a real non-link directory")


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino
