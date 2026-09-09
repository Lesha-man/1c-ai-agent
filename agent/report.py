from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from tools.workspace import WorkspaceDiff

from .state import AttemptRecord, CriterionResult, EvidenceRef, TaskState, TaskStatus

_FINAL_REPORT_FILE = "final-report.json"
_MAX_REPORT_BYTES = 2 * 1024 * 1024
_MAX_RUNTIME_REASON_CHARS = 512


class FinalReportError(RuntimeError):
    """A public final report cannot be built or persisted safely."""


@dataclass(frozen=True, slots=True)
class ModelReportProvenance:
    provider: str
    model: str
    sdk_version: str | None = None

    def __post_init__(self) -> None:
        if not self.provider.strip() or not self.model.strip():
            raise ValueError("model report provenance requires provider and model")
        if self.sdk_version is not None and not self.sdk_version.strip():
            raise ValueError("model sdk_version must be non-empty when provided")


@dataclass(frozen=True, slots=True)
class ToolReportProvenance:
    capability: str
    provider: str
    revision: str | None = None
    backend_id: str | None = None
    implementation: str | None = None
    capability_digest: str | None = None
    trust: str | None = None

    def __post_init__(self) -> None:
        if not self.capability.strip() or not self.provider.strip():
            raise ValueError("tool report provenance requires capability and provider")
        if self.revision is not None and not self.revision.strip():
            raise ValueError("tool revision must be non-empty when provided")
        for value, field in (
            (self.backend_id, "tool backend_id"),
            (self.implementation, "tool implementation"),
            (self.trust, "tool trust"),
        ):
            if value is not None and (
                not value.strip()
                or len(value) > 256
                or any(marker in value for marker in ("\x00", "\r", "\n"))
            ):
                raise ValueError(f"{field} is outside its bound")
        if self.capability_digest is not None and (
            len(self.capability_digest) != 64
            or any(character not in "0123456789abcdef" for character in self.capability_digest)
        ):
            raise ValueError("tool capability_digest must be a lowercase SHA-256")

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "capability": self.capability,
            "provider": self.provider,
            "revision": self.revision,
        }
        for field in ("backend_id", "implementation", "capability_digest", "trust"):
            value = getattr(self, field)
            if value is not None:
                payload[field] = value
        return payload


@dataclass(frozen=True, slots=True)
class FinalReport:
    payload: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        return dict(self.payload)

    def to_json(self) -> str:
        return json.dumps(
            self.payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    def render_text(self) -> str:
        changed = self.payload["changed_resources"]
        attempts = self.payload["attempts"]
        evidence = self.payload["evidence_refs"]
        blocker = self.payload["blocker"]
        manual_action = self.payload["manual_action"]
        runtime_reason = self.payload["runtime_reason"]
        model = self.payload["model_provenance"]
        tools = self.payload["tool_provenance"]
        model_text = "unknown"
        if isinstance(model, dict):
            model_text = f"{model.get('provider', 'unknown')}/{model.get('model', 'unknown')}"
        tool_text = "none"
        if isinstance(tools, list):
            rendered = [
                f"{item.get('capability', 'unknown')}={item.get('provider', 'unknown')}"
                for item in tools
                if isinstance(item, dict)
            ]
            if rendered:
                tool_text = ", ".join(rendered)
        lines = [
            f"Task {self.payload['task_id']}: {self.payload['outcome']}",
            f"Goal: {self.payload['goal']}",
            f"Verified: {'yes' if self.payload['verified'] is True else 'no'}",
            f"Changed resources: {len(changed) if isinstance(changed, list) else 0}",
            f"Attempts: {len(attempts) if isinstance(attempts, list) else 0}",
            f"Criteria: {_criterion_summary(self.payload['criteria'])}",
            f"Evidence refs: {len(evidence) if isinstance(evidence, list) else 0}",
            f"Model: {model_text}",
            f"Tools: {tool_text}",
        ]
        if isinstance(runtime_reason, str) and runtime_reason:
            lines.append(f"Runtime: {runtime_reason}")
        if isinstance(blocker, dict):
            lines.append(f"Blocker: {blocker.get('kind', 'unknown')}")
        if isinstance(manual_action, str) and manual_action:
            lines.append(f"Manual action: {manual_action}")
        return "\n".join(lines)


def build_final_report(
    state: TaskState,
    diff: WorkspaceDiff,
    model: ModelReportProvenance,
    *,
    tool_provenance: tuple[ToolReportProvenance, ...] = (),
    runtime_blocked: bool = False,
    ambiguous_mutation: bool = False,
    runtime_reason: str | None = None,
) -> FinalReport:
    changed_resources = sorted(
        {
            *(item.path.value for item in diff.stats),
            *(resource for attempt in state.attempts for resource in attempt.changed_resources),
        }
    )
    criteria = [
        {
            "criterion_id": item.criterion_id,
            "revision": item.revision,
            "requirement": item.requirement,
            "verification_kind": item.verification_kind.value,
            "required": item.required,
            "result": item.result.value,
            "evidence_ids": list(item.evidence_ids),
        }
        for item in state.acceptance_criteria
    ]
    required = [item for item in state.acceptance_criteria if item.required]
    verified = (
        state.status is TaskStatus.COMPLETED
        and not runtime_blocked
        and not ambiguous_mutation
        and all(item.result is CriterionResult.PASSED for item in required)
    )
    public_runtime_reason = _public_runtime_reason(
        runtime_reason,
        enabled=runtime_blocked or ambiguous_mutation,
    )
    payload: dict[str, object] = {
        "schema_version": 1,
        "task_id": state.task_id,
        "goal": state.goal,
        "outcome": state.status.value,
        "verified": verified,
        "runtime_blocked": runtime_blocked,
        "ambiguous_mutation": ambiguous_mutation,
        "runtime_reason": public_runtime_reason,
        "created_at": state.created_at,
        "updated_at": state.updated_at,
        "changed_resources": changed_resources,
        "diff": {
            "base_snapshot": diff.base_snapshot.value,
            "truncated": diff.truncated,
            "stats": [
                {
                    "path": item.path.value,
                    "kind": item.kind.value,
                    "added_lines": item.added_lines,
                    "removed_lines": item.removed_lines,
                    "before_size": item.before_size,
                    "after_size": item.after_size,
                }
                for item in diff.stats
            ],
        },
        "attempts": [_attempt_payload(item) for item in state.attempts],
        "checks": [
            {
                "attempt_id": attempt.attempt_id,
                "criterion_id": item.criterion_id,
                "criterion_revision": item.criterion_revision,
                "result": item.result.value,
                "evidence_ids": list(item.evidence_ids),
            }
            for attempt in state.attempts
            for item in attempt.verification_results
        ],
        "criteria": criteria,
        "acceptance_observations": [
            _acceptance_observation_payload(item)
            for item in state.evidence
            if item.observation_summary is not None
        ],
        "evidence_refs": [_evidence_payload(item) for item in state.evidence],
        "plan_revisions": [
            {
                "revision": item.revision,
                "plan_id": item.plan_id,
                "created_at": item.created_at,
                "evidence_ids": list(item.evidence_ids),
            }
            for item in state.plan_revisions
        ],
        "model_provenance": {
            "provider": model.provider,
            "model": model.model,
            "sdk_version": model.sdk_version,
        },
        "tool_provenance": [item.to_dict() for item in tool_provenance],
        "blocker": _blocker_payload(state),
        "failure": _failure_payload(state),
        "mutation_resolutions": [
            {
                "resolution_id": item.resolution_id,
                "attempt_id": item.attempt_id,
                "operation_id": item.operation_id,
                "resolved_state": item.resolved_state.value,
                "recorded_at": item.recorded_at,
                "evidence_ids": list(item.evidence_ids),
            }
            for item in state.mutation_resolutions
        ],
        "manual_action": _manual_action(
            state,
            ambiguous_mutation=ambiguous_mutation,
            runtime_reason=public_runtime_reason,
        ),
    }
    return FinalReport(payload)


def persist_final_report(task_dir: Path, report: FinalReport) -> Path:
    original = Path(task_dir)
    try:
        info = original.lstat()
    except OSError as exc:
        raise FinalReportError(
            "task directory is unavailable for final report persistence"
        ) from exc
    if not stat.S_ISDIR(info.st_mode) or original.is_symlink():
        raise FinalReportError("task directory must be a real directory")
    directory = original.resolve(strict=True)
    data = report.to_json().encode("utf-8")
    if len(data) > _MAX_REPORT_BYTES:
        raise FinalReportError("final report exceeds the public report size bound")
    destination = directory / _FINAL_REPORT_FILE
    temp = directory / f".{_FINAL_REPORT_FILE}.{uuid4().hex}.tmp"
    try:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, destination)
    except OSError as exc:
        raise FinalReportError("cannot persist final report") from exc
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
    return destination


def _attempt_payload(attempt: AttemptRecord) -> dict[str, object]:
    return {
        "attempt_number": attempt.attempt_number,
        "attempt_id": attempt.attempt_id,
        "plan_revision": attempt.plan_revision,
        "started_at": attempt.started_at,
        "finished_at": attempt.finished_at,
        "status": attempt.status.value,
        "intended_scope": list(attempt.intended_scope),
        "changed_resources": list(attempt.changed_resources),
        "diff_evidence_ids": list(attempt.diff_evidence_ids),
        "tool_outcomes": [
            {
                "operation_id": item.operation_id,
                "capability": item.capability.value,
                "status": item.status.value,
                "mutation_state": item.mutation_state.value,
                "recorded_at": item.recorded_at,
                "evidence_ids": list(item.evidence_ids),
                "failure_kind": None if item.failure_kind is None else item.failure_kind.value,
                "retryability": None if item.retryability is None else item.retryability.value,
                "diagnostic_truncated": item.diagnostic_truncated,
            }
            for item in attempt.tool_outcomes
        ],
        "verification_results": [
            {
                "criterion_id": item.criterion_id,
                "criterion_revision": item.criterion_revision,
                "result": item.result.value,
                "evidence_ids": list(item.evidence_ids),
            }
            for item in attempt.verification_results
        ],
    }


def _acceptance_observation_payload(item: EvidenceRef) -> dict[str, object]:
    assert item.observation_summary is not None
    return {
        "evidence_id": item.evidence_id,
        "criterion_id": item.criterion_id,
        "criterion_revision": item.criterion_revision,
        "verification_kind": (
            None if item.verification_kind is None else item.verification_kind.value
        ),
        "summary": item.observation_summary,
        "authoritative": item.authoritative,
    }


def _evidence_payload(item: EvidenceRef) -> dict[str, object]:
    return {
        "evidence_id": item.evidence_id,
        "kind": item.kind.value,
        "source": item.source,
        "recorded_at": item.recorded_at,
        "criterion_id": item.criterion_id,
        "criterion_revision": item.criterion_revision,
        "verification_kind": (
            None if item.verification_kind is None else item.verification_kind.value
        ),
        "attempt_id": item.attempt_id,
        "operation_id": item.operation_id,
        "authoritative": item.authoritative,
    }


def _blocker_payload(state: TaskState) -> dict[str, object] | None:
    if state.blocker is None:
        return None
    return {
        "kind": state.blocker.kind.value,
        "evidence_ids": list(state.blocker.evidence_ids),
    }


def _failure_payload(state: TaskState) -> dict[str, object] | None:
    if state.failure is None:
        return None
    return {
        "kind": state.failure.kind.value,
        "retryability": state.failure.retryability.value,
        "evidence_ids": list(state.failure.evidence_ids),
    }


def _public_runtime_reason(value: str | None, *, enabled: bool) -> str | None:
    if not enabled or value is None:
        return None
    compact = " ".join(value.split())
    if not compact:
        return None
    return compact[:_MAX_RUNTIME_REASON_CHARS]


def _manual_action(
    state: TaskState,
    *,
    ambiguous_mutation: bool,
    runtime_reason: str | None,
) -> str | None:
    if ambiguous_mutation:
        return "Recreate or reconcile the disposable TEST environment before resuming."
    if runtime_reason is not None:
        return "Review runtime_reason and retained task evidence before retrying the same durable task."
    if state.status is TaskStatus.NEEDS_HUMAN:
        return "Review referenced evidence and resolve the recorded human-decision blocker."
    if state.status is TaskStatus.BLOCKED:
        return "Resolve the recorded blocker and referenced evidence before resuming."
    if state.status is TaskStatus.UNSUPPORTED:
        return "Adjust task scope or provide the required supported capability before resuming."
    if state.status is TaskStatus.FAILED:
        return "Review failed checks and referenced evidence before starting another attempt."
    if state.status is TaskStatus.CANCELLED:
        return "Start a new task if the cancelled request should be attempted again."
    return None


def _criterion_summary(value: object) -> str:
    if not isinstance(value, list):
        return "0/0 passed"
    required_items = [
        item for item in value if isinstance(item, dict) and item.get("required") is True
    ]
    passed = sum(1 for item in required_items if item.get("result") == "passed")
    return f"{passed}/{len(required_items)} passed"


__all__ = [
    "FinalReport",
    "FinalReportError",
    "ModelReportProvenance",
    "ToolReportProvenance",
    "build_final_report",
    "persist_final_report",
]
