from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from typing import TypeVar

from ._state_common import CriterionResult, EvidenceKind, TaskStateError, VerificationKind
from ._state_evidence import AcceptanceCriterion, CriterionVerification, EvidenceRef, PlanRevision

EnumT = TypeVar("EnumT", bound=Enum)


def _enum(enum_type: type[EnumT], value: object, field_name: str) -> EnumT:
    raw = _string(value, field_name)
    try:
        return enum_type(raw)
    except ValueError as exc:
        raise TaskStateError(f"{field_name} has unsupported value: {raw}") from exc


def _optional_enum(
    enum_type: type[EnumT],
    value: object,
    field_name: str,
) -> EnumT | None:
    if value is None:
        return None
    return _enum(enum_type, value, field_name)


def _mapping(value: object, field_name: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise TaskStateError(f"{field_name} must be an object")
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise TaskStateError(f"{field_name} keys must be strings")
        result[key] = item
    return result


def _list(value: object, field_name: str) -> list[object]:
    if not isinstance(value, list):
        raise TaskStateError(f"{field_name} must be an array")
    return list(value)


def _string(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise TaskStateError(f"{field_name} must be a string")
    return value


def _optional_string(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    return _string(value, field_name)


def _integer(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TaskStateError(f"{field_name} must be an integer")
    return value


def _optional_integer(value: object, field_name: str) -> int | None:
    if value is None:
        return None
    return _integer(value, field_name)


def _boolean(value: object, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise TaskStateError(f"{field_name} must be a boolean")
    return value


def _string_tuple(value: object, field_name: str) -> tuple[str, ...]:
    return tuple(_string(item, field_name) for item in _list(value, field_name))


def _exact_keys(data: Mapping[str, object], expected: set[str], field_name: str) -> None:
    actual = set(data)
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        details: list[str] = []
        if missing:
            details.append(f"missing={missing}")
        if extra:
            details.append(f"extra={extra}")
        raise TaskStateError(f"{field_name} has unexpected shape: {', '.join(details)}")


def _evidence_to_dict(item: EvidenceRef) -> dict[str, object]:
    return {
        "evidence_id": item.evidence_id,
        "kind": item.kind.value,
        "source": item.source,
        "recorded_at": item.recorded_at,
        "summary": item.summary,
        "artifact_ref": item.artifact_ref,
        "criterion_id": item.criterion_id,
        "criterion_revision": item.criterion_revision,
        "verification_kind": None
        if item.verification_kind is None
        else item.verification_kind.value,
        "attempt_id": item.attempt_id,
        "operation_id": item.operation_id,
        "authoritative": item.authoritative,
        "observation_summary": item.observation_summary,
    }


def _evidence_from_dict(value: object) -> EvidenceRef:
    data = _mapping(value, "evidence")
    legacy_keys = {
        "evidence_id",
        "kind",
        "source",
        "recorded_at",
        "summary",
        "artifact_ref",
        "criterion_id",
        "criterion_revision",
        "verification_kind",
        "attempt_id",
        "operation_id",
        "authoritative",
    }
    actual = set(data)
    if actual not in (legacy_keys, legacy_keys | {"observation_summary"}):
        missing = sorted(legacy_keys - actual)
        extra = sorted(actual - legacy_keys - {"observation_summary"})
        details: list[str] = []
        if missing:
            details.append(f"missing={missing}")
        if extra:
            details.append(f"extra={extra}")
        raise TaskStateError(f"evidence has unexpected shape: {', '.join(details)}")
    return EvidenceRef(
        evidence_id=_string(data["evidence_id"], "evidence_id"),
        kind=_enum(EvidenceKind, data["kind"], "evidence kind"),
        source=_string(data["source"], "evidence source"),
        recorded_at=_string(data["recorded_at"], "evidence recorded_at"),
        summary=_string(data["summary"], "evidence summary"),
        artifact_ref=_optional_string(data["artifact_ref"], "evidence artifact_ref"),
        criterion_id=_optional_string(data["criterion_id"], "criterion_id"),
        criterion_revision=_optional_integer(data["criterion_revision"], "criterion_revision"),
        verification_kind=_optional_enum(
            VerificationKind, data["verification_kind"], "evidence verification_kind"
        ),
        attempt_id=_optional_string(data["attempt_id"], "evidence attempt_id"),
        operation_id=_optional_string(data["operation_id"], "evidence operation_id"),
        authoritative=_boolean(data["authoritative"], "evidence authoritative"),
        observation_summary=_optional_string(
            data.get("observation_summary"),
            "evidence observation_summary",
        ),
    )


def _criterion_to_dict(item: AcceptanceCriterion) -> dict[str, object]:
    return {
        "criterion_id": item.criterion_id,
        "revision": item.revision,
        "requirement": item.requirement,
        "verification_kind": item.verification_kind.value,
        "required": item.required,
        "result": item.result.value,
        "evidence_ids": list(item.evidence_ids),
    }


def _criterion_from_dict(value: object) -> AcceptanceCriterion:
    data = _mapping(value, "acceptance criterion")
    _exact_keys(
        data,
        {
            "criterion_id",
            "revision",
            "requirement",
            "verification_kind",
            "required",
            "result",
            "evidence_ids",
        },
        "acceptance criterion",
    )
    return AcceptanceCriterion(
        criterion_id=_string(data["criterion_id"], "criterion_id"),
        revision=_integer(data["revision"], "criterion revision"),
        requirement=_string(data["requirement"], "criterion requirement"),
        verification_kind=_enum(
            VerificationKind,
            data["verification_kind"],
            "criterion verification_kind",
        ),
        required=_boolean(data["required"], "criterion required"),
        result=_enum(CriterionResult, data["result"], "criterion result"),
        evidence_ids=_string_tuple(data["evidence_ids"], "criterion evidence_ids"),
    )


def _verification_to_dict(item: CriterionVerification) -> dict[str, object]:
    return {
        "criterion_id": item.criterion_id,
        "criterion_revision": item.criterion_revision,
        "result": item.result.value,
        "evidence_ids": list(item.evidence_ids),
    }


def _verification_from_dict(value: object) -> CriterionVerification:
    data = _mapping(value, "criterion verification")
    _exact_keys(
        data,
        {"criterion_id", "criterion_revision", "result", "evidence_ids"},
        "criterion verification",
    )
    return CriterionVerification(
        criterion_id=_string(data["criterion_id"], "verification criterion_id"),
        criterion_revision=_integer(
            data["criterion_revision"],
            "verification criterion_revision",
        ),
        result=_enum(CriterionResult, data["result"], "verification result"),
        evidence_ids=_string_tuple(data["evidence_ids"], "verification evidence_ids"),
    )


def _plan_to_dict(item: PlanRevision) -> dict[str, object]:
    return {
        "revision": item.revision,
        "plan_id": item.plan_id,
        "created_at": item.created_at,
        "summary": item.summary,
        "evidence_ids": list(item.evidence_ids),
    }


def _plan_from_dict(value: object) -> PlanRevision:
    data = _mapping(value, "plan revision")
    _exact_keys(
        data,
        {"revision", "plan_id", "created_at", "summary", "evidence_ids"},
        "plan revision",
    )
    return PlanRevision(
        revision=_integer(data["revision"], "plan revision"),
        plan_id=_string(data["plan_id"], "plan_id"),
        created_at=_string(data["created_at"], "plan created_at"),
        summary=_string(data["summary"], "plan summary"),
        evidence_ids=_string_tuple(data["evidence_ids"], "plan evidence_ids"),
    )
