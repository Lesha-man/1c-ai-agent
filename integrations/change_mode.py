from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from agent._planner_types import (
    ExpectedMutationClass,
    Plan,
    PlanChangeClass,
    PlannedResourceKind,
)
from agent.authoring import InitialAuthoringDecision, InitialAuthoringResult
from agent.change_policy import (
    ChangeMode,
    ExtensionEligibility,
    MutationTarget,
    select_change_target,
)
from agent.runtime_store import RuntimeStoreError
from agent.state import TaskState, TaskStatus
from tools.model import DEFAULT_MODEL_CONTROLS, ModelControls
from tools.onec import CapabilityName
from tools.workspace import WorkspaceError, WorkspacePath, WorkspaceSnapshot

from .scoped_workspace import ScopedRuntimeWorkspace

_TARGET_SCHEMA_VERSION = 1
_TARGET_FILE = "change-target.json"
_SAFE_EXTENSION_SOURCE_PATHS = frozenset({"ext/managedapplicationmodule.bsl"})


class ChangeModeError(RuntimeError):
    pass


class _InitialAuthor(Protocol):
    async def author(
        self,
        state: TaskState,
        plan: Plan,
        *,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> InitialAuthoringResult: ...


class _CheckpointStore(Protocol):
    def save_checkpoint(
        self,
        state: TaskState,
        checkpoint: WorkspaceSnapshot,
        *,
        updated_at: str,
    ) -> object: ...


@dataclass(frozen=True, slots=True)
class ChangeTargetRecord:
    task_id: str
    change_mode: ChangeMode
    mutation_target: MutationTarget | None
    plan_id: str
    plan_revision: int
    reason: str
    schema_version: int = _TARGET_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != _TARGET_SCHEMA_VERSION:
            raise ValueError("unsupported change-target schema version")
        if not self.task_id.strip() or not self.plan_id.strip() or not self.reason.strip():
            raise ValueError("change-target record requires non-empty identity and reason")
        if self.plan_revision < 1:
            raise ValueError("change-target plan revision must be positive")
        if self.mutation_target is not None and not isinstance(
            self.mutation_target,
            MutationTarget,
        ):
            raise TypeError("mutation_target must be a MutationTarget or None")


class ChangeTargetStore:
    """Durable repository-owned policy decision outside provider/model task state."""

    def __init__(self, task_dir: Path) -> None:
        self._path = Path(task_dir).resolve(strict=False) / _TARGET_FILE

    def load(self) -> ChangeTargetRecord | None:
        if not os.path.lexists(self._path):
            return None
        try:
            info = self._path.lstat()
            if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                raise ChangeModeError("change-target state must be a regular file")
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ChangeModeError("durable change-target state is unreadable") from exc
        if not isinstance(raw, dict) or set(raw) != {
            "schema_version",
            "task_id",
            "change_mode",
            "mutation_target",
            "plan_id",
            "plan_revision",
            "reason",
        }:
            raise ChangeModeError("durable change-target state has an invalid schema")
        raw_target = raw["mutation_target"]
        if raw_target is not None and not isinstance(raw_target, str):
            raise ChangeModeError("durable mutation_target must be text or null")
        try:
            return ChangeTargetRecord(
                task_id=_text(raw, "task_id"),
                change_mode=ChangeMode(_text(raw, "change_mode")),
                mutation_target=(None if raw_target is None else MutationTarget(raw_target)),
                plan_id=_text(raw, "plan_id"),
                plan_revision=_integer(raw, "plan_revision"),
                reason=_text(raw, "reason"),
                schema_version=_integer(raw, "schema_version"),
            )
        except (TypeError, ValueError) as exc:
            raise ChangeModeError("durable change-target state is invalid") from exc

    def record_decision(
        self,
        *,
        task_id: str,
        mode: ChangeMode,
        target: MutationTarget | None,
        plan: Plan,
        reason: str,
    ) -> ChangeTargetRecord:
        current = self.load()
        requested = ChangeTargetRecord(
            task_id=task_id,
            change_mode=mode,
            mutation_target=target,
            plan_id=plan.plan_id,
            plan_revision=plan.revision,
            reason=reason,
        )
        if current is not None:
            if (
                current.task_id != requested.task_id
                or current.change_mode is not requested.change_mode
            ):
                raise ChangeModeError("change policy identity changed since task creation")
            if current.mutation_target is not None:
                if requested.mutation_target is not current.mutation_target:
                    raise ChangeModeError(
                        "resume/change policy would select a different durable mutation target"
                    )
                if current.plan_id == plan.plan_id and current.plan_revision > plan.revision:
                    raise ChangeModeError("change-target state is ahead of the persisted plan")
                # Target identity is immutable, but every accepted replan owns fresh durable
                # provenance. Rewriting this sidecar is safe because the checkpoint fingerprint
                # intentionally binds only the immutable target identity.
                self._write(requested)
                return requested
            if current.plan_id == plan.plan_id and current.plan_revision > plan.revision:
                raise ChangeModeError("change-target state is ahead of the persisted plan")
        self._write(requested)
        return requested

    def assert_resume(
        self,
        *,
        state: TaskState,
        mode: ChangeMode,
        workspace: ScopedRuntimeWorkspace,
    ) -> ChangeTargetRecord | None:
        current = self.load()
        if current is None:
            if workspace.policy_fingerprint is not None:
                raise ChangeModeError("persisted policy checkpoint lost its change-target record")
            return None
        if current.task_id != state.task_id or current.change_mode is not mode:
            raise ChangeModeError("change mode changed since the durable task selected its target")
        if not state.plan_revisions:
            raise ChangeModeError("durable change target exists without persisted plan provenance")
        latest = state.plan_revisions[-1]
        latest_identity = (latest.plan_id, latest.revision)
        current_identity = (current.plan_id, current.plan_revision)
        if current.mutation_target is None:
            if workspace.policy_fingerprint is not None:
                raise ChangeModeError("blocked change target cannot own a mutation checkpoint")
            if current_identity != latest_identity:
                raise ChangeModeError(
                    "durable blocked target does not match the latest persisted plan provenance"
                )
            return current

        if not any(
            item.plan_id == current.plan_id and item.revision == current.plan_revision
            for item in state.plan_revisions
        ):
            raise ChangeModeError("selected mutation target has no durable plan provenance")
        safe_pre_mutation = _safe_pre_mutation_state(state)
        if current_identity != latest_identity and not safe_pre_mutation:
            raise ChangeModeError(
                "selected mutation target does not match the latest persisted plan provenance"
            )
        if mode is ChangeMode.DIRECT and (
            current.mutation_target is not MutationTarget.BASE_CONFIGURATION
        ):
            raise ChangeModeError("direct mode cannot resume an extension mutation target")
        if mode is ChangeMode.EXTENSION_ONLY and (
            current.mutation_target is not MutationTarget.EXTENSION
        ):
            raise ChangeModeError("extension-only mode cannot resume a base mutation target")

        fingerprint = change_target_fingerprint(current)
        if workspace.policy_fingerprint is None:
            # Crash window: change-target.json was durably replaced but the corresponding
            # checkpoint was not. Only the pre-mutation authoring phase may continue here.
            # Leave the old checkpoint untouched; authoring will re-evaluate the latest plan,
            # bind the same immutable target and save the policy checkpoint before mutation.
            if not safe_pre_mutation:
                raise ChangeModeError(
                    "durable change target is missing checkpointed policy provenance"
                )
            return current
        if workspace.policy_fingerprint != fingerprint:
            raise ChangeModeError(
                "durable change target disagrees with checkpointed policy provenance"
            )
        try:
            workspace.bind_policy(fingerprint, current.mutation_target)
        except WorkspaceError as exc:
            raise ChangeModeError(
                "checkpointed mutation target conflicts with the active workspace target"
            ) from exc
        return current

    def _write(self, record: ChangeTargetRecord) -> None:
        directory = self._path.parent
        if not directory.is_dir():
            raise ChangeModeError("task directory is unavailable for change-target persistence")
        payload = _record_payload(record)
        data = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        temp = directory / f".{_TARGET_FILE}.{uuid4().hex}.tmp"
        try:
            with temp.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self._path)
        except OSError as exc:
            raise ChangeModeError("cannot persist durable change-target state") from exc
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


class PolicyAwareInitialAuthor:
    """Select and checkpoint a repository-owned mutation target before model authoring."""

    def __init__(
        self,
        inner: _InitialAuthor,
        workspace: ScopedRuntimeWorkspace,
        target_store: ChangeTargetStore,
        checkpoint_store: _CheckpointStore,
        *,
        mode: ChangeMode,
        allow_direct_fallback: bool,
    ) -> None:
        self._inner = inner
        self._workspace = workspace
        self._store = target_store
        self._checkpoint_store = checkpoint_store
        self._mode = mode
        self._allow_direct_fallback = allow_direct_fallback

    async def author(
        self,
        state: TaskState,
        plan: Plan,
        *,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> InitialAuthoringResult:
        try:
            eligibility = extension_eligibility(plan, self._workspace)
            decision = select_change_target(
                self._mode,
                eligibility,
                allow_direct_fallback=self._allow_direct_fallback,
            )
            record = self._store.record_decision(
                task_id=state.task_id,
                mode=self._mode,
                target=decision.target,
                plan=plan,
                reason=decision.reason,
            )
            if decision.target is not None:
                fingerprint = change_target_fingerprint(record)
                self._workspace.bind_policy(fingerprint, decision.target)
                checkpoint = self._workspace.create_attempt_snapshot()
                self._checkpoint_store.save_checkpoint(
                    state,
                    checkpoint,
                    updated_at=state.updated_at,
                )
        except (ChangeModeError, RuntimeStoreError, WorkspaceError) as exc:
            return InitialAuthoringResult(
                InitialAuthoringDecision.BLOCKED,
                (),
                f"change-mode target binding failed: {exc}",
            )
        if decision.target is None:
            return InitialAuthoringResult(
                InitialAuthoringDecision.BLOCKED,
                (),
                decision.reason,
            )
        return await self._inner.author(state, plan, controls=controls)


def extension_eligibility(
    plan: Plan,
    workspace: ScopedRuntimeWorkspace,
) -> ExtensionEligibility:
    if plan.change_class is not PlanChangeClass.CODE_ONLY:
        return ExtensionEligibility(
            False,
            f"{plan.change_class.value} plans are not extension-safe in the current policy",
        )
    if plan.expected_mutation is not ExpectedMutationClass.SOURCE_EDIT:
        return ExtensionEligibility(
            False,
            f"{plan.expected_mutation.value} mutation is not an extension source edit",
        )
    mutating = tuple(item for item in plan.resources if item.mutating)
    if not mutating:
        return ExtensionEligibility(False, "plan has no mutating resource")
    for item in mutating:
        if item.kind is not PlannedResourceKind.SOURCE_PATH:
            return ExtensionEligibility(
                False,
                f"mutating resource {item.resource_id} is not a source path",
            )
        if not item.reference.casefold().endswith(".bsl"):
            return ExtensionEligibility(
                False,
                f"mutating source {item.reference} is not a BSL module",
            )
        try:
            path = WorkspacePath(item.reference)
        except ValueError:
            return ExtensionEligibility(False, f"mutating source path is unsafe: {item.reference}")
        if path.value.casefold() not in _SAFE_EXTENSION_SOURCE_PATHS:
            return ExtensionEligibility(
                False,
                f"mutating source {item.reference} is not certified for safe extension attachment mode",
            )
        if not workspace.extension_has(path):
            return ExtensionEligibility(
                False,
                f"task extension does not own the authorized source path: {item.reference}",
            )
    used = {capability for step in plan.implementation_steps for capability in step.capabilities}
    if CapabilityName.DUMP_OBJECTS in used:
        return ExtensionEligibility(
            False,
            "extension execution cannot use base-source mutation capability dump-objects",
        )
    return ExtensionEligibility(
        True,
        "all mutating sources are repository-certified safe-mode client modules owned by the task extension",
    )


def change_target_fingerprint(record: ChangeTargetRecord) -> str:
    # Plan provenance and explanatory text legitimately change on every accepted replan.
    # Checkpoints bind only the immutable safety identity so provenance can advance without
    # changing or switching the already-selected mutation scope.
    payload = {
        "schema_version": record.schema_version,
        "task_id": record.task_id,
        "change_mode": record.change_mode.value,
        "mutation_target": (
            None if record.mutation_target is None else record.mutation_target.value
        ),
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _safe_pre_mutation_state(state: TaskState) -> bool:
    return state.status is TaskStatus.EXECUTING and state.current_attempt is None


def _record_payload(record: ChangeTargetRecord) -> dict[str, object]:
    return {
        "schema_version": record.schema_version,
        "task_id": record.task_id,
        "change_mode": record.change_mode.value,
        "mutation_target": (
            None if record.mutation_target is None else record.mutation_target.value
        ),
        "plan_id": record.plan_id,
        "plan_revision": record.plan_revision,
        "reason": record.reason,
    }


def _text(payload: dict[str, object], key: str) -> str:
    value = payload[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be non-empty text")
    return value


def _integer(payload: dict[str, object], key: str) -> int:
    value = payload[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{key} must be an integer")
    return value


__all__ = [
    "ChangeModeError",
    "ChangeTargetRecord",
    "ChangeTargetStore",
    "PolicyAwareInitialAuthor",
    "change_target_fingerprint",
    "extension_eligibility",
]
