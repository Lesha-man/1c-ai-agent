from __future__ import annotations

from tools.onec import FailureKind, Retryability

from ._state_codec_common import (
    _boolean,
    _enum,
    _exact_keys,
    _integer,
    _list,
    _mapping,
    _optional_enum,
    _optional_string,
    _string,
    _string_tuple,
    _verification_from_dict,
    _verification_to_dict,
)
from ._state_common import (
    AttemptStatus,
    BlockerKind,
    MutationState,
    TaskFailureKind,
    ToolOutcomeStatus,
)
from ._state_outcomes import (
    AttemptRecord,
    Blocker,
    MutationResolution,
    TaskFailure,
    ToolOutcome,
)


def _tool_outcome_to_dict(item: ToolOutcome) -> dict[str, object]:
    return {
        "operation_id": item.operation_id,
        "capability": item.capability,
        "status": item.status.value,
        "mutation_state": item.mutation_state.value,
        "recorded_at": item.recorded_at,
        "evidence_ids": list(item.evidence_ids),
        "failure_kind": None if item.failure_kind is None else item.failure_kind.value,
        "retryability": None if item.retryability is None else item.retryability.value,
        "diagnostic": item.diagnostic,
        "diagnostic_truncated": item.diagnostic_truncated,
    }


def _tool_outcome_from_dict(value: object) -> ToolOutcome:
    data = _mapping(value, "tool outcome")
    _exact_keys(
        data,
        {
            "operation_id",
            "capability",
            "status",
            "mutation_state",
            "recorded_at",
            "evidence_ids",
            "failure_kind",
            "retryability",
            "diagnostic",
            "diagnostic_truncated",
        },
        "tool outcome",
    )
    return ToolOutcome(
        operation_id=_string(data["operation_id"], "operation_id"),
        capability=_string(data["capability"], "capability"),
        status=_enum(ToolOutcomeStatus, data["status"], "tool outcome status"),
        mutation_state=_enum(MutationState, data["mutation_state"], "mutation_state"),
        recorded_at=_string(data["recorded_at"], "tool outcome recorded_at"),
        evidence_ids=_string_tuple(data["evidence_ids"], "tool outcome evidence_ids"),
        failure_kind=_optional_enum(FailureKind, data["failure_kind"], "failure_kind"),
        retryability=_optional_enum(Retryability, data["retryability"], "retryability"),
        diagnostic=_optional_string(data["diagnostic"], "tool outcome diagnostic"),
        diagnostic_truncated=_boolean(
            data["diagnostic_truncated"], "diagnostic_truncated"
        ),
    )


def _attempt_to_dict(item: AttemptRecord) -> dict[str, object]:
    return {
        "attempt_number": item.attempt_number,
        "attempt_id": item.attempt_id,
        "plan_revision": item.plan_revision,
        "started_at": item.started_at,
        "finished_at": item.finished_at,
        "status": item.status.value,
        "intended_scope": list(item.intended_scope),
        "changed_resources": list(item.changed_resources),
        "tool_outcomes": [_tool_outcome_to_dict(outcome) for outcome in item.tool_outcomes],
        "diff_evidence_ids": list(item.diff_evidence_ids),
        "verification_results": [
            _verification_to_dict(result) for result in item.verification_results
        ],
        "failure_diagnosis": item.failure_diagnosis,
    }


def _attempt_from_dict(value: object) -> AttemptRecord:
    data = _mapping(value, "attempt")
    _exact_keys(
        data,
        {
            "attempt_number",
            "attempt_id",
            "plan_revision",
            "started_at",
            "finished_at",
            "status",
            "intended_scope",
            "changed_resources",
            "tool_outcomes",
            "diff_evidence_ids",
            "verification_results",
            "failure_diagnosis",
        },
        "attempt",
    )
    return AttemptRecord(
        attempt_number=_integer(data["attempt_number"], "attempt_number"),
        attempt_id=_string(data["attempt_id"], "attempt_id"),
        plan_revision=_integer(data["plan_revision"], "attempt plan_revision"),
        started_at=_string(data["started_at"], "attempt started_at"),
        finished_at=_optional_string(data["finished_at"], "attempt finished_at"),
        status=_enum(AttemptStatus, data["status"], "attempt status"),
        intended_scope=_string_tuple(data["intended_scope"], "attempt intended_scope"),
        changed_resources=_string_tuple(
            data["changed_resources"], "attempt changed_resources"
        ),
        tool_outcomes=tuple(
            _tool_outcome_from_dict(item)
            for item in _list(data["tool_outcomes"], "tool_outcomes")
        ),
        diff_evidence_ids=_string_tuple(
            data["diff_evidence_ids"], "attempt diff_evidence_ids"
        ),
        verification_results=tuple(
            _verification_from_dict(item)
            for item in _list(data["verification_results"], "verification_results")
        ),
        failure_diagnosis=_optional_string(
            data["failure_diagnosis"], "failure_diagnosis"
        ),
    )


def _mutation_resolution_to_dict(item: MutationResolution) -> dict[str, object]:
    return {
        "resolution_id": item.resolution_id,
        "attempt_id": item.attempt_id,
        "operation_id": item.operation_id,
        "resolved_state": item.resolved_state.value,
        "recorded_at": item.recorded_at,
        "evidence_ids": list(item.evidence_ids),
    }


def _mutation_resolution_from_dict(value: object) -> MutationResolution:
    data = _mapping(value, "mutation resolution")
    _exact_keys(
        data,
        {
            "resolution_id",
            "attempt_id",
            "operation_id",
            "resolved_state",
            "recorded_at",
            "evidence_ids",
        },
        "mutation resolution",
    )
    return MutationResolution(
        resolution_id=_string(data["resolution_id"], "mutation resolution_id"),
        attempt_id=_string(data["attempt_id"], "mutation resolution attempt_id"),
        operation_id=_string(data["operation_id"], "mutation resolution operation_id"),
        resolved_state=_enum(
            MutationState,
            data["resolved_state"],
            "mutation resolution resolved_state",
        ),
        recorded_at=_string(data["recorded_at"], "mutation resolution recorded_at"),
        evidence_ids=_string_tuple(
            data["evidence_ids"], "mutation resolution evidence_ids"
        ),
    )


def _blocker_to_dict(item: Blocker) -> dict[str, object]:
    return {
        "kind": item.kind.value,
        "summary": item.summary,
        "evidence_ids": list(item.evidence_ids),
    }


def _blocker_from_dict(value: object) -> Blocker:
    data = _mapping(value, "blocker")
    _exact_keys(data, {"kind", "summary", "evidence_ids"}, "blocker")
    return Blocker(
        kind=_enum(BlockerKind, data["kind"], "blocker kind"),
        summary=_string(data["summary"], "blocker summary"),
        evidence_ids=_string_tuple(data["evidence_ids"], "blocker evidence_ids"),
    )


def _task_failure_to_dict(item: TaskFailure) -> dict[str, object]:
    return {
        "kind": item.kind.value,
        "summary": item.summary,
        "retryability": item.retryability.value,
        "evidence_ids": list(item.evidence_ids),
    }


def _task_failure_from_dict(value: object) -> TaskFailure:
    data = _mapping(value, "task failure")
    _exact_keys(data, {"kind", "summary", "retryability", "evidence_ids"}, "task failure")
    return TaskFailure(
        kind=_enum(TaskFailureKind, data["kind"], "task failure kind"),
        summary=_string(data["summary"], "task failure summary"),
        retryability=_enum(Retryability, data["retryability"], "task failure retryability"),
        evidence_ids=_string_tuple(data["evidence_ids"], "task failure evidence_ids"),
    )
