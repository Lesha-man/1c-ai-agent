from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from tools.model import DEFAULT_MODEL_CONTROLS, ModelControls
from tools.onec import DEFAULT_CONTROLS, OperationControls
from tools.workspace import Workspace, WorkspaceError, WorkspaceSnapshot

from ._executor_types import SourceEdit
from ._orchestrator_types import OrchestrationResult
from ._planner_types import Plan, PlanningDecision, PlanningResult
from .authoring import InitialAuthoringDecision, InitialAuthoringResult
from .discovery import DiscoveryBundle, DiscoveryRequest
from .resource_limits import graceful_resource_limits_enabled
from .runtime_store import (
    MutationWindowStatus,
    RuntimeManifest,
    RuntimeStoreError,
    TaskRunStore,
    state_sha256,
)
from .state import Blocker, BlockerKind, EvidenceKind, EvidenceRef, TaskState, TaskStatus

_MAX_RUNTIME_CYCLES = 4
_STOP_STATUSES = frozenset(
    {
        TaskStatus.COMPLETED,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
        TaskStatus.UNSUPPORTED,
    }
)


class DiscoveryPort(Protocol):
    async def discover(
        self,
        request: DiscoveryRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> DiscoveryBundle: ...


class PlannerPort(Protocol):
    async def plan(
        self,
        state: TaskState,
        discovery: DiscoveryBundle,
        *,
        now: str,
        model_controls: ModelControls = DEFAULT_MODEL_CONTROLS,
        operation_controls: OperationControls = DEFAULT_CONTROLS,
    ) -> PlanningResult: ...


class InitialAuthoringPort(Protocol):
    async def author(
        self,
        state: TaskState,
        plan: Plan,
        *,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> InitialAuthoringResult: ...


class OrchestrationPort(Protocol):
    async def run(
        self,
        state: TaskState,
        plan: Plan,
        edits: tuple[SourceEdit, ...],
        *,
        now: Callable[[], str],
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OrchestrationResult: ...


class InterruptedRunRecovery(Protocol):
    """Recreate TEST-only external state after a process died in a mutation window."""

    async def recover_disposable_environment(
        self,
        state: TaskState,
        plan: Plan,
        *,
        now: str,
        controls: OperationControls,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class RuntimeIdentity:
    config_fingerprint: str
    source_origin: str
    source_revision: str

    def __post_init__(self) -> None:
        if not self.config_fingerprint.strip():
            raise ValueError("runtime config fingerprint must be non-empty")
        if not self.source_origin.strip() or not self.source_revision.strip():
            raise ValueError("runtime source origin and revision must be non-empty")


@dataclass(frozen=True, slots=True)
class RuntimeControls:
    model: ModelControls = DEFAULT_MODEL_CONTROLS
    operation: OperationControls = DEFAULT_CONTROLS
    max_cycles: int = _MAX_RUNTIME_CYCLES

    def __post_init__(self) -> None:
        if self.max_cycles < 1:
            raise ValueError("runtime max_cycles must be positive")


_DEFAULT_RUNTIME_CONTROLS = RuntimeControls()


@dataclass(frozen=True, slots=True)
class RuntimeRunResult:
    state: TaskState
    reason: str
    ambiguous_mutation: bool = False
    runtime_blocked: bool = False


class TaskRunner:
    """Durable provider-neutral local task lifecycle around the existing agent components."""

    def __init__(
        self,
        discovery: DiscoveryPort,
        planner: PlannerPort,
        authoring: InitialAuthoringPort,
        orchestrator: OrchestrationPort,
        workspace: Workspace,
        identity: RuntimeIdentity,
        *,
        interrupted_recovery: InterruptedRunRecovery | None = None,
    ) -> None:
        self._discovery = discovery
        self._planner = planner
        self._authoring = authoring
        self._orchestrator = orchestrator
        self._workspace = workspace
        self._identity = identity
        self._interrupted_recovery = interrupted_recovery
        self._validated_checkpoint: WorkspaceSnapshot | None = None

    def initialize_task(
        self,
        store: TaskRunStore,
        *,
        task_id: str,
        goal: str,
        now: str,
        max_attempts: int = 3,
    ) -> TaskState:
        state = TaskState.create(
            task_id=task_id,
            goal=goal,
            created_at=now,
            max_attempts=max_attempts,
        )
        baseline = self._workspace.create_task_baseline()
        manifest = RuntimeManifest(
            task_id=task_id,
            workspace_id=self._workspace.workspace_id,
            workspace_root=str(self._workspace.root.resolve(strict=False)),
            config_fingerprint=self._identity.config_fingerprint,
            source_origin=self._identity.source_origin,
            source_revision=self._identity.source_revision,
            baseline=baseline,
            checkpoint=baseline,
            checkpoint_state_sha256=state_sha256(state),
            created_at=now,
            updated_at=now,
        )
        store.initialize(state, manifest)
        self._validated_checkpoint = baseline
        return state

    async def preflight_resume(self, store: TaskRunStore) -> RuntimeRunResult | None:
        """Validate durable identity, plan and workspace before external TEST mutation."""

        state = store.load_state()
        manifest = store.load_manifest()
        try:
            manifest.assert_identity(
                task_id=state.task_id,
                workspace_id=self._workspace.workspace_id,
                workspace_root=self._workspace.root,
                config_fingerprint=self._identity.config_fingerprint,
                source_origin=self._identity.source_origin,
                source_revision=self._identity.source_revision,
            )
            if state.plan_revisions:
                plan = store.load_plan()
                if plan is None:
                    return RuntimeRunResult(
                        state,
                        "durable task has plan revisions but no persisted executable plan",
                        runtime_blocked=True,
                    )
            elif state.status in {TaskStatus.EXECUTING, TaskStatus.RETRYING, TaskStatus.VERIFYING}:
                return RuntimeRunResult(
                    state,
                    "persisted executable phase has no durable executable plan",
                    runtime_blocked=True,
                )
            marker_status = store.mutation_window_status()
            if marker_status is MutationWindowStatus.AMBIGUOUS:
                self._validated_checkpoint = None
            else:
                current = await self._read_only_checkpoint(manifest.checkpoint)
                mismatch = _snapshot_mismatch(current, manifest.checkpoint)
                if mismatch is not None:
                    self._validated_checkpoint = None
                    return RuntimeRunResult(state, mismatch, runtime_blocked=True)
                self._validated_checkpoint = current
        except (RuntimeStoreError, WorkspaceError) as exc:
            self._validated_checkpoint = None
            return RuntimeRunResult(
                state,
                _component_failure_reason(
                    "runtime resume identity/baseline validation failed",
                    exc,
                ),
                runtime_blocked=True,
            )
        return None

    async def cancel_before_mutation(
        self,
        store: TaskRunStore,
        *,
        now: str,
        reason: str = "cancelled while preparing disposable TEST environment",
    ) -> RuntimeRunResult:
        state = store.load_state()
        if state.is_terminal:
            return RuntimeRunResult(state, reason)
        stopped = state.transition(TaskStatus.CANCELLED, updated_at=now)
        stable = await self._persist_read_only_state(store, stopped, now=now)
        return stable or RuntimeRunResult(stopped, reason)

    async def run(
        self,
        store: TaskRunStore,
        request: DiscoveryRequest,
        *,
        now: Callable[[], str],
        controls: RuntimeControls = _DEFAULT_RUNTIME_CONTROLS,
    ) -> RuntimeRunResult:
        state = store.load_state()
        if request.task_goal != state.goal:
            return RuntimeRunResult(
                state,
                "discovery request goal does not match durable task goal",
                runtime_blocked=True,
            )
        prepared = await self._prepare_resume(store, now=now, controls=controls)
        if isinstance(prepared, RuntimeRunResult):
            return prepared
        state = prepared

        for _cycle in range(controls.max_cycles):
            if state.status in _STOP_STATUSES:
                return RuntimeRunResult(state, f"task stopped in {state.status.value} state")
            if state.status in {TaskStatus.CREATED, TaskStatus.DISCOVERING, TaskStatus.PLANNING}:
                planned = await self._discover_and_plan(
                    store,
                    state,
                    request,
                    now=now,
                    controls=controls,
                )
                if isinstance(planned, RuntimeRunResult):
                    return planned
                state, plan = planned
            elif state.status is TaskStatus.EXECUTING:
                persisted_plan = store.load_plan()
                if persisted_plan is None:
                    return RuntimeRunResult(
                        state,
                        "executing task has no persisted executable plan",
                        runtime_blocked=True,
                    )
                plan = persisted_plan
            else:
                return RuntimeRunResult(
                    state,
                    f"runtime cannot safely resume persisted {state.status.value} phase",
                    runtime_blocked=True,
                )

            executed = await self._execute(
                store,
                state,
                plan,
                now=now,
                controls=controls,
            )
            if executed.state.status is TaskStatus.PLANNING:
                state = executed.state
                continue
            return executed

        reason = "runtime cycle budget exhausted before a terminal outcome"
        if graceful_resource_limits_enabled() and state.status is TaskStatus.PLANNING:
            yielded = state.transition(
                TaskStatus.NEEDS_HUMAN,
                updated_at=now(),
                blocker=Blocker(BlockerKind.RESOURCE_LIMIT, reason),
            )
            stable = await self._persist_read_only_state(store, yielded, now=now())
            return stable or RuntimeRunResult(yielded, reason)
        return RuntimeRunResult(state, reason, runtime_blocked=True)

    async def _prepare_resume(
        self,
        store: TaskRunStore,
        *,
        now: Callable[[], str],
        controls: RuntimeControls,
    ) -> TaskState | RuntimeRunResult:
        blocked = await self.preflight_resume(store)
        if blocked is not None:
            return blocked
        state = store.load_state()
        manifest = store.load_manifest()
        marker_status = store.mutation_window_status()
        if marker_status is MutationWindowStatus.AMBIGUOUS:
            return await self._recover_ambiguous(
                store,
                state,
                manifest,
                now=now,
                controls=controls,
            )

        current = self._validated_checkpoint
        if current is None:
            current = await asyncio.to_thread(self._workspace.create_attempt_snapshot)
        mismatch = _snapshot_mismatch(current, manifest.checkpoint)
        if mismatch is not None:
            self._validated_checkpoint = None
            return RuntimeRunResult(state, mismatch, runtime_blocked=True)
        if marker_status is MutationWindowStatus.RECORDED:
            store.close_mutation_window()
        if manifest.checkpoint_state_sha256 != state_sha256(state):
            store.save_checkpoint(state, current, updated_at=now())
        if state.status in {TaskStatus.BLOCKED, TaskStatus.NEEDS_HUMAN}:
            resumed = state.transition(TaskStatus.PLANNING, updated_at=now())
            stable = await self._persist_read_only_state(store, resumed, now=now())
            return stable or resumed
        return state

    async def _recover_ambiguous(
        self,
        store: TaskRunStore,
        state: TaskState,
        manifest: RuntimeManifest,
        *,
        now: Callable[[], str],
        controls: RuntimeControls,
    ) -> TaskState | RuntimeRunResult:
        marker = store.load_mutation_window()
        if marker is None:
            raise RuntimeStoreError("ambiguous mutation status lost its marker")
        plan = store.load_plan()
        if plan is None:
            return RuntimeRunResult(
                state,
                "interrupted mutation has no persisted plan for TEST recovery",
                ambiguous_mutation=True,
                runtime_blocked=True,
            )
        if self._interrupted_recovery is None:
            return RuntimeRunResult(
                state,
                "interrupted mutation requires disposable TEST recovery before resume",
                ambiguous_mutation=True,
                runtime_blocked=True,
            )
        if marker.pre_checkpoint_id != manifest.checkpoint.snapshot_id.value:
            return RuntimeRunResult(
                state,
                "interrupted mutation checkpoint no longer matches its pre-call marker",
                ambiguous_mutation=True,
                runtime_blocked=True,
            )
        self._validated_checkpoint = None
        try:
            await asyncio.to_thread(self._workspace.rollback_attempt, manifest.checkpoint)
            await self._interrupted_recovery.recover_disposable_environment(
                marker.pre_state,
                plan,
                now=now(),
                controls=controls.operation,
            )
            current = await asyncio.to_thread(self._workspace.create_attempt_snapshot)
        except asyncio.CancelledError:
            return RuntimeRunResult(
                state,
                "interrupted TEST recovery was cancelled; mutation remains ambiguous",
                ambiguous_mutation=True,
                runtime_blocked=True,
            )
        except Exception as exc:  # noqa: BLE001
            reason = _component_failure_reason(
                "interrupted TEST recovery failed; mutation remains ambiguous",
                exc,
            )
            return RuntimeRunResult(
                state,
                reason,
                ambiguous_mutation=True,
                runtime_blocked=True,
            )
        mismatch = _snapshot_mismatch(current, manifest.checkpoint)
        if mismatch is not None:
            return RuntimeRunResult(
                state,
                f"TEST recovery did not restore the persisted workspace checkpoint: {mismatch}",
                ambiguous_mutation=True,
                runtime_blocked=True,
            )
        recovered_at = now()
        evidence = EvidenceRef(
            evidence_id=f"runtime-recovery-{marker.pre_state_sha256[:16]}",
            kind=EvidenceKind.IMPLEMENTATION,
            source="agent.runtime",
            recorded_at=recovered_at,
            summary="disposable TEST environment recreated after interrupted mutation",
            artifact_ref=f"mutation-window:{marker.pre_state_sha256}",
        )
        recovered_state = marker.pre_state.add_evidence(evidence, updated_at=recovered_at)
        try:
            store.save_state(recovered_state)
            store.save_checkpoint(recovered_state, current, updated_at=recovered_at)
        except RuntimeStoreError as exc:
            reason = _component_failure_reason(
                "TEST recovery persistence failed; mutation remains ambiguous",
                exc,
            )
            return RuntimeRunResult(
                marker.pre_state,
                reason,
                ambiguous_mutation=True,
                runtime_blocked=True,
            )
        try:
            store.close_mutation_window()
        except RuntimeStoreError as exc:
            return RuntimeRunResult(
                recovered_state,
                _component_failure_reason("TEST recovery marker cleanup failed", exc),
                runtime_blocked=True,
            )
        self._validated_checkpoint = current
        return recovered_state

    async def _discover_and_plan(
        self,
        store: TaskRunStore,
        state: TaskState,
        request: DiscoveryRequest,
        *,
        now: Callable[[], str],
        controls: RuntimeControls,
    ) -> tuple[TaskState, Plan] | RuntimeRunResult:
        if state.status is TaskStatus.CREATED:
            state = state.transition(TaskStatus.DISCOVERING, updated_at=now())
            stable = await self._persist_read_only_state(store, state, now=now())
            if stable is not None:
                return stable
        try:
            discovery = await self._discovery.discover(request, controls.operation)
            planning = await self._planner.plan(
                state,
                discovery,
                now=now(),
                model_controls=controls.model,
                operation_controls=controls.operation,
            )
        except asyncio.CancelledError:
            cancelled = state.transition(TaskStatus.CANCELLED, updated_at=now())
            stable = await self._persist_read_only_state(store, cancelled, now=now())
            return stable or RuntimeRunResult(cancelled, "discovery/planning cancelled")
        if planning.decision is not PlanningDecision.PLAN or planning.plan is None:
            stable = await self._persist_read_only_state(store, planning.state, now=now())
            return stable or RuntimeRunResult(planning.state, planning.reason)

        store.save_plan(planning.plan)
        stable = await self._persist_read_only_state(store, planning.state, now=now())
        if stable is not None:
            return stable
        return planning.state, planning.plan

    async def _execute(
        self,
        store: TaskRunStore,
        state: TaskState,
        plan: Plan,
        *,
        now: Callable[[], str],
        controls: RuntimeControls,
    ) -> RuntimeRunResult:
        try:
            authoring = await self._authoring.author(state, plan, controls=controls.model)
        except asyncio.CancelledError:
            stopped = state.transition(TaskStatus.CANCELLED, updated_at=now())
            stable = await self._persist_read_only_state(store, stopped, now=now())
            return stable or RuntimeRunResult(stopped, "initial authoring cancelled")
        if authoring.decision is not InitialAuthoringDecision.SUCCEEDED:
            cancelled = authoring.decision is InitialAuthoringDecision.CANCELLED
            target = TaskStatus.CANCELLED if cancelled else TaskStatus.BLOCKED
            reason = (
                "initial authoring cancelled"
                if cancelled
                else "initial authoring blocked before mutation"
            )
            blocker = None
            if target is TaskStatus.BLOCKED:
                blocker = Blocker(BlockerKind.SAFETY_BOUNDARY, reason)
            stopped = state.transition(target, updated_at=now(), blocker=blocker)
            stable = await self._persist_read_only_state(store, stopped, now=now())
            return stable or RuntimeRunResult(stopped, reason)

        mismatch = await self._checkpoint_mismatch(store)
        if mismatch is not None:
            return RuntimeRunResult(state, mismatch, runtime_blocked=True)
        self._validated_checkpoint = None
        store.open_mutation_window(state, opened_at=now())
        try:
            result = await self._orchestrator.run(
                state,
                plan,
                authoring.edits,
                now=now,
                controls=controls.operation,
            )
        except asyncio.CancelledError:
            return RuntimeRunResult(
                state,
                "runtime cancelled while a mutating call was in flight",
                ambiguous_mutation=True,
                runtime_blocked=True,
            )
        except Exception as exc:  # noqa: BLE001
            reason = _component_failure_reason(
                "runtime failed while a mutating call was in flight",
                exc,
            )
            return RuntimeRunResult(
                state,
                reason,
                ambiguous_mutation=True,
                runtime_blocked=True,
            )

        try:
            store.save_state(result.state)
            checkpoint = await asyncio.to_thread(self._workspace.create_attempt_snapshot)
            store.save_checkpoint(result.state, checkpoint, updated_at=now())
            self._validated_checkpoint = checkpoint
        except (RuntimeStoreError, WorkspaceError) as exc:
            self._validated_checkpoint = None
            reason = _component_failure_reason(
                "post-mutation persistence failed; mutation remains ambiguous",
                exc,
            )
            return RuntimeRunResult(
                state,
                reason,
                ambiguous_mutation=True,
                runtime_blocked=True,
            )
        try:
            store.close_mutation_window()
        except RuntimeStoreError as exc:
            return RuntimeRunResult(
                result.state,
                _component_failure_reason("recorded mutation marker cleanup failed", exc),
                runtime_blocked=True,
            )
        return RuntimeRunResult(result.state, result.reason)

    async def _checkpoint_mismatch(self, store: TaskRunStore) -> str | None:
        manifest = store.load_manifest()
        self._validated_checkpoint = None
        current = await asyncio.to_thread(self._workspace.create_attempt_snapshot)
        return _snapshot_mismatch(current, manifest.checkpoint)

    async def _persist_read_only_state(
        self,
        store: TaskRunStore,
        state: TaskState,
        *,
        now: str,
    ) -> RuntimeRunResult | None:
        manifest = store.load_manifest()
        current = await self._read_only_checkpoint(manifest.checkpoint)
        mismatch = _snapshot_mismatch(current, manifest.checkpoint)
        if mismatch is not None:
            self._validated_checkpoint = None
            return RuntimeRunResult(store.load_state(), mismatch, runtime_blocked=True)
        store.save_state(state)
        store.save_checkpoint(state, current, updated_at=now)
        self._validated_checkpoint = current
        return None

    async def _read_only_checkpoint(self, expected: WorkspaceSnapshot) -> WorkspaceSnapshot:
        current = self._validated_checkpoint
        if current is not None and current.snapshot_id == expected.snapshot_id:
            method = getattr(self._workspace, "quick_snapshot_matches", None)
            if callable(method):
                observed = await asyncio.to_thread(method, expected)
                if observed is True:
                    return expected
        return await asyncio.to_thread(self._workspace.create_attempt_snapshot)


def _component_failure_reason(label: str, exc: Exception) -> str:
    return f"{label} ({type(exc).__name__})"


def _snapshot_mismatch(current: WorkspaceSnapshot, expected: WorkspaceSnapshot) -> str | None:
    if current.workspace_id != expected.workspace_id:
        return "workspace identity changed since the persisted checkpoint"
    if current.snapshot_id != expected.snapshot_id:
        return "workspace content changed outside the durable task lifecycle"
    return None


__all__ = [
    "DiscoveryPort",
    "InitialAuthoringPort",
    "InterruptedRunRecovery",
    "OrchestrationPort",
    "PlannerPort",
    "RuntimeControls",
    "RuntimeIdentity",
    "RuntimeRunResult",
    "TaskRunner",
]
