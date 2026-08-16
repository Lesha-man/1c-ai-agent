from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityName,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceKind,
)
from tools.onec import (
    EvidenceKind as ToolEvidenceKind,
)
from tools.onec import MutationState as ToolMutationState
from tools.workspace import WorkspaceDiff

from ._executor_record import record_operation
from ._planner_types import PlanChangeClass
from .state import (
    MAX_EVIDENCE_SUMMARY_CHARS,
    EvidenceKind,
    EvidenceRef,
    TaskState,
    TaskStateError,
)

MUTATION_CLASSIFICATION_SCHEMA_VERSION = 1
MUTATION_POLICY_VERSION = "onec-8.3.27.1644-v2"
_MAX_CLASSIFIED_PATHS = 32
_CLASSIFICATION_FACT_CHUNK_CHARS = min(1_600, MAX_EVIDENCE_SUMMARY_CHARS - 128)


class MutationClass(StrEnum):
    CODE_ONLY = "code-only"
    METADATA_STRUCTURAL = "metadata-structural"
    FORM_INTERFACE_ONLY = "form-interface-only"
    MIXED = "mixed"
    NO_OP = "no-op"
    UNKNOWN = "unknown"


class DatabaseUpdateRequirement(StrEnum):
    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"


class MutationUpdateDecision(StrEnum):
    SKIPPED = "skipped"
    UPDATED = "updated"
    FAILED = "failed"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class MutationClassification:
    mutation_class: MutationClass
    database_update_required: DatabaseUpdateRequirement
    policy_version: str
    changed_paths: tuple[str, ...]
    facts: tuple[str, ...]
    schema_version: int = MUTATION_CLASSIFICATION_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != MUTATION_CLASSIFICATION_SCHEMA_VERSION:
            raise ValueError("unsupported mutation classification schema version")
        if not self.policy_version.strip():
            raise ValueError("mutation classification requires policy_version")
        if len(self.changed_paths) != len(set(self.changed_paths)):
            raise ValueError("mutation classification changed_paths must be unique")
        if not self.facts:
            raise ValueError("mutation classification requires evidence facts")


@dataclass(frozen=True, slots=True)
class MutationUpdateResult:
    decision: MutationUpdateDecision
    classification: MutationClassification
    state: TaskState
    reason: str
    update_called: bool = False


class _PathMutationKind(StrEnum):
    CODE = "code"
    STRUCTURAL = "structural"
    FORM = "form"
    UNKNOWN = "unknown"


_STRUCTURAL_ROOTS = frozenset(
    {
        "AccountingRegisters",
        "AccumulationRegisters",
        "BusinessProcesses",
        "CalculationRegisters",
        "Catalogs",
        "ChartsOfAccounts",
        "ChartsOfCalculationTypes",
        "ChartsOfCharacteristicTypes",
        "Constants",
        "DefinedTypes",
        "Documents",
        "Enums",
        "ExchangePlans",
        "InformationRegisters",
        "Tasks",
    }
)
_POLICY = {
    MutationClass.CODE_ONLY: DatabaseUpdateRequirement.NO,
    MutationClass.METADATA_STRUCTURAL: DatabaseUpdateRequirement.YES,
    MutationClass.FORM_INTERFACE_ONLY: DatabaseUpdateRequirement.YES,
    MutationClass.MIXED: DatabaseUpdateRequirement.UNKNOWN,
    MutationClass.NO_OP: DatabaseUpdateRequirement.NO,
    MutationClass.UNKNOWN: DatabaseUpdateRequirement.UNKNOWN,
}


def classify_mutation(
    diff: WorkspaceDiff,
    *,
    planned_change_class: PlanChangeClass | None = None,
) -> MutationClassification:
    stats = diff.stats
    if not stats:
        noop_facts = ["actual diff contains no changed paths"]
        _append_planner_fact(noop_facts, planned_change_class, MutationClass.NO_OP)
        return _classification(MutationClass.NO_OP, (), tuple(noop_facts))
    if len(stats) > _MAX_CLASSIFIED_PATHS:
        overflow_facts = [
            (
                f"actual diff contains {len(stats)} paths, exceeding classifier bound "
                f"{_MAX_CLASSIFIED_PATHS}"
            ),
            (
                f"changed_paths retains only the first {_MAX_CLASSIFIED_PATHS} path identities "
                "for bounded overflow evidence"
            ),
        ]
        _append_planner_fact(overflow_facts, planned_change_class, MutationClass.UNKNOWN)
        return _classification(
            MutationClass.UNKNOWN,
            tuple(item.path.value for item in stats[:_MAX_CLASSIFIED_PATHS]),
            tuple(overflow_facts),
        )

    path_kinds: list[_PathMutationKind] = []
    facts: list[str] = []
    changed_paths: list[str] = []
    for item in stats:
        path = item.path
        kind, rule = _classify_path(path.parts, path.value)
        path_kinds.append(kind)
        changed_paths.append(path.value)
        facts.append(f"{path.value}: {item.kind.value}; {rule}")

    kinds = set(path_kinds)
    if _PathMutationKind.UNKNOWN in kinds:
        mutation_class = MutationClass.UNKNOWN
    elif kinds == {_PathMutationKind.CODE}:
        mutation_class = MutationClass.CODE_ONLY
    elif kinds == {_PathMutationKind.STRUCTURAL}:
        mutation_class = MutationClass.METADATA_STRUCTURAL
    elif kinds == {_PathMutationKind.FORM}:
        mutation_class = MutationClass.FORM_INTERFACE_ONLY
    else:
        mutation_class = MutationClass.MIXED
    _append_planner_fact(facts, planned_change_class, mutation_class)
    return _classification(mutation_class, tuple(changed_paths), tuple(facts))


def record_mutation_classification(
    state: TaskState,
    classification: MutationClassification,
    *,
    attempt_id: str,
    operation_id: str,
    now: str,
) -> tuple[TaskState, tuple[str, ...]]:
    current = state.current_attempt
    if current is None or current.attempt_id != attempt_id:
        raise TaskStateError("mutation classification requires the current in-progress attempt")
    evidence_id = f"{attempt_id}:{operation_id}:classification"
    summary = (
        f"schema={classification.schema_version}; class={classification.mutation_class.value}; "
        f"database_update_required={classification.database_update_required.value}; "
        f"policy={classification.policy_version}; changed_paths={len(classification.changed_paths)}; "
        f"facts={len(classification.facts)}"
    )
    evidence = EvidenceRef(
        evidence_id=evidence_id,
        kind=EvidenceKind.IMPLEMENTATION,
        source="mutation.classification",
        recorded_at=now,
        summary=summary,
        artifact_ref=(
            f"mutation-classification:{classification.policy_version}:"
            f"{classification.mutation_class.value}"
        ),
        attempt_id=attempt_id,
        operation_id=operation_id,
    )
    working = state.add_evidence(evidence, updated_at=now)
    evidence_ids = [evidence_id]
    for fact_index, fact in enumerate(classification.facts, start=1):
        chunks = tuple(
            fact[offset : offset + _CLASSIFICATION_FACT_CHUNK_CHARS]
            for offset in range(0, len(fact), _CLASSIFICATION_FACT_CHUNK_CHARS)
        ) or ("",)
        for chunk_index, chunk in enumerate(chunks, start=1):
            fact_id = f"{attempt_id}:{operation_id}:fact:{fact_index}:{chunk_index}"
            fact_evidence = EvidenceRef(
                evidence_id=fact_id,
                kind=EvidenceKind.IMPLEMENTATION,
                source="mutation.classification.fact",
                recorded_at=now,
                summary=(
                    f"fact {fact_index}/{len(classification.facts)} "
                    f"chunk {chunk_index}/{len(chunks)}: {chunk}"
                ),
                attempt_id=attempt_id,
                operation_id=operation_id,
            )
            working = working.add_evidence(fact_evidence, updated_at=now)
            evidence_ids.append(fact_id)
    return working, tuple(evidence_ids)


async def enforce_database_update_policy(
    tools: OneCTools,
    state: TaskState,
    diff: WorkspaceDiff,
    *,
    attempt_id: str,
    operation_id: str,
    now: str,
    planned_change_class: PlanChangeClass | None = None,
    controls: OperationControls = DEFAULT_CONTROLS,
) -> MutationUpdateResult:
    classification = classify_mutation(diff, planned_change_class=planned_change_class)
    working, _ = record_mutation_classification(
        state,
        classification,
        attempt_id=attempt_id,
        operation_id=f"{operation_id}:classification",
        now=now,
    )
    requirement = classification.database_update_required
    if classification.mutation_class is MutationClass.NO_OP:
        return MutationUpdateResult(
            MutationUpdateDecision.BLOCKED,
            classification,
            working,
            "no-op mutation is an execution/planning anomaly; database update is forbidden",
        )
    if requirement is DatabaseUpdateRequirement.UNKNOWN:
        return MutationUpdateResult(
            MutationUpdateDecision.BLOCKED,
            classification,
            working,
            "mutation classification cannot safely decide whether UpdateDBCfg is required",
        )
    if requirement is DatabaseUpdateRequirement.NO:
        return MutationUpdateResult(
            MutationUpdateDecision.SKIPPED,
            classification,
            working,
            "current policy proves UpdateDBCfg is not required for the actual diff",
        )

    capability = tools.capabilities().get(CapabilityName.UPDATE_DATABASE)
    if capability is None or not capability.available:
        reason = (
            "not declared" if capability is None else capability.unavailable_reason or "unavailable"
        )
        return MutationUpdateResult(
            MutationUpdateDecision.BLOCKED,
            classification,
            working,
            f"required update_database capability is unavailable: {reason}",
        )

    result = await tools.update_database(controls)
    working, _ = record_operation(
        working,
        attempt_id=attempt_id,
        operation_id=operation_id,
        result=result,
        now=now,
    )
    safety = _database_update_result_safety(result)
    unknown_mutation = result.status is OperationStatus.UNKNOWN or (
        result.failure is not None and result.failure.mutation_state is ToolMutationState.UNKNOWN
    )
    if unknown_mutation:
        reason = "UpdateDBCfg mutation state is unknown and requires reconciliation"
        if safety is not None:
            reason += f"; result safety violation: {safety}"
        return MutationUpdateResult(
            MutationUpdateDecision.UNKNOWN,
            classification,
            working,
            reason,
            True,
        )
    if safety is not None:
        return MutationUpdateResult(
            MutationUpdateDecision.BLOCKED,
            classification,
            working,
            safety,
            True,
        )
    if result.succeeded:
        return MutationUpdateResult(
            MutationUpdateDecision.UPDATED,
            classification,
            working,
            "required UpdateDBCfg completed with authoritative evidence",
            True,
        )
    if result.status is OperationStatus.UNAVAILABLE:
        decision = MutationUpdateDecision.BLOCKED
    else:
        decision = MutationUpdateDecision.FAILED
    return MutationUpdateResult(
        decision,
        classification,
        working,
        "required UpdateDBCfg did not succeed; later acceptance verification must not proceed",
        True,
    )


def _classification(
    mutation_class: MutationClass,
    changed_paths: tuple[str, ...],
    facts: tuple[str, ...],
) -> MutationClassification:
    return MutationClassification(
        mutation_class,
        _POLICY[mutation_class],
        MUTATION_POLICY_VERSION,
        changed_paths,
        facts,
    )


def _classify_path(parts: tuple[str, ...], value: str) -> tuple[_PathMutationKind, str]:
    if value.casefold().endswith(".bsl"):
        return _PathMutationKind.CODE, "BSL source path => code-only"
    if value == "Configuration.xml":
        return (
            _PathMutationKind.STRUCTURAL,
            "configuration-root metadata is conservatively database-configuration structural",
        )
    if ("Forms" in parts or (parts and parts[0] == "CommonForms")) and value.casefold().endswith(
        ".xml"
    ):
        return _PathMutationKind.FORM, "managed-form XML path => form/interface-only"
    if parts and parts[0] in _STRUCTURAL_ROOTS and value.casefold().endswith(".xml"):
        return (
            _PathMutationKind.STRUCTURAL,
            f"metadata XML under database-structural root {parts[0]}",
        )
    return _PathMutationKind.UNKNOWN, "path is not covered by the reviewed mutation policy"


def _append_planner_fact(
    facts: list[str],
    planned_change_class: PlanChangeClass | None,
    actual: MutationClass,
) -> None:
    if planned_change_class is None:
        return
    facts.append(f"planner intent={planned_change_class.value}; actual class={actual.value}")


def _database_update_result_safety(result: OperationResult[Any]) -> str | None:
    if result.operation is not CapabilityName.UPDATE_DATABASE:
        return (
            f"update_database returned operation {result.operation.value!r} instead of "
            f"{CapabilityName.UPDATE_DATABASE.value!r}"
        )
    if result.scope != OperationScope.full():
        return "UpdateDBCfg must report full configuration scope"
    known_mutation = result.succeeded or (
        result.failure is not None
        and result.failure.mutation_state in {ToolMutationState.MUTATED, ToolMutationState.UNKNOWN}
    )
    if known_mutation:
        affected = result.affected_resources
        if len(affected) != 1 or affected[0].kind is not ResourceKind.CONFIGURATION:
            return "UpdateDBCfg mutation must report exactly one configuration affected resource"
    if result.succeeded and not any(
        item.kind is ToolEvidenceKind.NATIVE_RESULT for item in result.evidence
    ):
        return "successful UpdateDBCfg requires authoritative native-result evidence"
    return None


__all__ = [
    "MUTATION_CLASSIFICATION_SCHEMA_VERSION",
    "MUTATION_POLICY_VERSION",
    "DatabaseUpdateRequirement",
    "MutationClass",
    "MutationClassification",
    "MutationUpdateDecision",
    "MutationUpdateResult",
    "classify_mutation",
    "enforce_database_update_policy",
    "record_mutation_classification",
]
