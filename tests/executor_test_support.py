from __future__ import annotations

import hashlib
from pathlib import Path
from typing import cast

from agent._planner_state import apply_plan
from agent.executor import CodeExecutor, ExecutionResult, SourceEdit
from agent.planner import (
    ExpectedMutationClass,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlanStep,
    PlanStepKind,
    VerificationStep,
)
from agent.state import AcceptanceCriterion, TaskState, TaskStatus, VerificationKind
from tools.onec import (
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    Diagnostic,
    FailureKind,
    MutationEffect,
    OneCTools,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
    SourcePath,
)
from tools.onec import EvidenceKind as ToolEvidenceKind
from tools.onec import EvidenceRef as ToolEvidenceRef
from tools.onec import MutationState as ToolMutationState
from tools.workspace import (
    ChangeKind,
    DiffStat,
    SnapshotFile,
    SnapshotId,
    Workspace,
    WorkspaceDiff,
    WorkspaceError,
    WorkspaceErrorKind,
    WorkspacePath,
    WorkspaceSnapshot,
)

NOW = "2026-08-14T04:00:00Z"
PATH = SourcePath("CommonModules/Calculation/Ext/Module.bsl")
OTHER = WorkspacePath("CommonModules/Other/Ext/Module.bsl")
ORIGINAL = b"Procedure Calculation()\n    Result = 1;\nEndProcedure\n"
UPDATED = "Procedure Calculation()\n    Result = 2;\nEndProcedure\n"


class FakeWorkspace:
    def __init__(self) -> None:
        self._files = {
            WorkspacePath(PATH.value): ORIGINAL,
            OTHER: b"Procedure Other()\nEndProcedure\n",
        }
        self._snapshots: dict[SnapshotId, dict[WorkspacePath, bytes]] = {}
        self._task_baseline: WorkspaceSnapshot | None = None
        self.rollback_count = 0
        self.snapshot_count = 0
        self.fail_diff = False

    @property
    def workspace_id(self) -> str:
        return "fake-workspace"

    @property
    def root(self) -> Path:
        return Path("/fake/workspace")

    @property
    def state_root(self) -> Path:
        return Path("/fake/state")

    def create_task_baseline(self) -> WorkspaceSnapshot:
        if self._task_baseline is None:
            self._task_baseline = self._snapshot()
        return self._task_baseline

    def create_attempt_snapshot(self) -> WorkspaceSnapshot:
        return self._snapshot()

    def read_bytes(self, path: WorkspacePath) -> bytes:
        return self._files[path]

    def write_bytes(self, path: WorkspacePath, content: bytes) -> None:
        self._files[path] = content

    def delete(self, path: WorkspacePath) -> None:
        self._files.pop(path, None)

    def diff(
        self,
        snapshot: WorkspaceSnapshot,
        *,
        context_lines: int = 3,
        max_patch_chars: int = 200_000,
    ) -> WorkspaceDiff:
        del context_lines
        if self.fail_diff:
            raise WorkspaceError(WorkspaceErrorKind.READ_FAILED, "forced diff failure")
        before = self._snapshots[snapshot.snapshot_id]
        paths = sorted(set(before) | set(self._files), key=lambda item: item.value)
        stats: list[DiffStat] = []
        patch_parts: list[str] = []
        for path in paths:
            old = before.get(path)
            new = self._files.get(path)
            if old == new:
                continue
            kind = (
                ChangeKind.ADDED
                if old is None
                else ChangeKind.DELETED
                if new is None
                else ChangeKind.MODIFIED
            )
            old_text = b"" if old is None else old
            new_text = b"" if new is None else new
            patch_parts.append(
                f"--- a/{path.value}\n+++ b/{path.value}\n- {old_text!r}\n+ {new_text!r}\n"
            )
            stats.append(
                DiffStat(
                    path,
                    kind,
                    added_lines=new_text.count(b"\n"),
                    removed_lines=old_text.count(b"\n"),
                    before_size=len(old_text),
                    after_size=len(new_text),
                )
            )
        patch = "".join(patch_parts)
        truncated = len(patch) > max_patch_chars
        return WorkspaceDiff(
            snapshot.snapshot_id,
            tuple(stats),
            patch[:max_patch_chars],
            truncated,
        )

    def rollback_attempt(self, snapshot: WorkspaceSnapshot) -> None:
        self.rollback_count += 1
        self._files = dict(self._snapshots[snapshot.snapshot_id])

    def rollback_task(self) -> None:
        if self._task_baseline is None:
            raise AssertionError("task baseline not created")
        self._files = dict(self._snapshots[self._task_baseline.snapshot_id])

    def cleanup(self) -> None:
        pass

    def _snapshot(self) -> WorkspaceSnapshot:
        self.snapshot_count += 1
        payload = b"\0".join(
            path.value.encode() + b"\0" + content
            for path, content in sorted(self._files.items(), key=lambda item: item[0].value)
        )
        snapshot_id = SnapshotId(hashlib.sha256(payload).hexdigest())
        files = tuple(
            SnapshotFile(path, hashlib.sha256(content).hexdigest(), len(content))
            for path, content in sorted(self._files.items(), key=lambda item: item[0].value)
        )
        snapshot = WorkspaceSnapshot(snapshot_id, self.workspace_id, files)
        self._snapshots[snapshot_id] = dict(self._files)
        return snapshot


class FakeTools:
    def __init__(self, workspace: FakeWorkspace) -> None:
        self.workspace = workspace
        self.calls: list[str] = []
        self.write_result: OperationResult[None] | None = None
        self.load_result: OperationResult[None] | None = None
        self.check_result: OperationResult[None] | None = None
        self.unauthorized_write = False
        self.written_override: bytes | None = None
        self.check_written_override: bytes | None = None
        self.capability_overrides: dict[CapabilityName, Capability] = {}

    def capabilities(self) -> CapabilityManifest:
        capabilities = {
            CapabilityName.WRITE_TEXT: _cap(
                CapabilityName.WRITE_TEXT,
                MutationEffect.WORKSPACE,
                partial=True,
            ),
            CapabilityName.LOAD_CHANGES: _cap(
                CapabilityName.LOAD_CHANGES,
                MutationEffect.INFOBASE,
                partial=True,
            ),
            CapabilityName.CHECK_CONFIGURATION: _cap(
                CapabilityName.CHECK_CONFIGURATION,
                MutationEffect.READ_ONLY,
            ),
        }
        capabilities.update(self.capability_overrides)
        return CapabilityManifest(tuple(capabilities.values()))

    async def write_text(
        self,
        path: SourcePath,
        content: str,
        controls: OperationControls,
    ) -> OperationResult[None]:
        del controls
        self.calls.append("write_text")
        result = self.write_result or _success_write(path)
        if result.succeeded:
            published = (
                content.encode("utf-8") if self.written_override is None else self.written_override
            )
            self.workspace.write_bytes(WorkspacePath(path.value), published)
            if self.unauthorized_write:
                self.workspace.write_bytes(OTHER, b"// unauthorized\n")
        return result

    async def load_changes(
        self,
        paths: tuple[SourcePath, ...],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[None]:
        del paths, controls
        self.calls.append("load_changes")
        return self.load_result or _success_load(scope)

    async def check_configuration(
        self,
        controls: OperationControls,
    ) -> OperationResult[None]:
        del controls
        self.calls.append("check_configuration")
        result = self.check_result or _success_check()
        if result.succeeded and self.check_written_override is not None:
            self.workspace.write_bytes(
                WorkspacePath(PATH.value),
                self.check_written_override,
            )
        return result

    async def update_database(self, controls: OperationControls) -> OperationResult[None]:
        del controls
        self.calls.append("update_database")
        raise AssertionError("code-only executor must never update the database")


def _cap(
    name: CapabilityName,
    effect: MutationEffect,
    *,
    partial: bool = False,
    available: bool = True,
    unavailable_reason: str | None = None,
) -> Capability:
    return Capability(
        name,
        available,
        effect,
        partial,
        effect is not MutationEffect.READ_ONLY,
        True,
        unavailable_reason=unavailable_reason,
    )


def _state_and_plan() -> tuple[TaskState, Plan]:
    criterion = AcceptanceCriterion(
        "criterion-designer",
        1,
        "The source-only module edit remains a valid 1C configuration.",
        VerificationKind.DESIGNER,
    )
    plan = Plan(
        "plan-25",
        1,
        "task-25",
        "Source-only: change the deterministic fixture module implementation",
        "Change exactly one discovered BSL module and validate it in Designer.",
        PlanChangeClass.CODE_ONLY,
        ExpectedMutationClass.SOURCE_EDIT,
        (
            PlannedResource(
                "source",
                PlannedResourceKind.SOURCE_PATH,
                PATH.value,
                True,
                "Direct discovered fixture source.",
                ("discovery-1",),
            ),
        ),
        (
            PlanStep(
                "write",
                PlanStepKind.IMPLEMENTATION,
                "Write the exact authorized BSL replacement.",
                ("source",),
                (CapabilityName.WRITE_TEXT,),
                (),
                True,
            ),
            PlanStep(
                "load",
                PlanStepKind.IMPLEMENTATION,
                "Load only the changed module object.",
                ("source",),
                (CapabilityName.LOAD_CHANGES,),
                ("write",),
                True,
            ),
        ),
        (
            CapabilityName.WRITE_TEXT,
            CapabilityName.LOAD_CHANGES,
            CapabilityName.CHECK_CONFIGURATION,
        ),
        (),
        (),
        (),
        (
            VerificationStep(
                "designer-check",
                VerificationKind.DESIGNER,
                "Run the required Designer configuration check.",
                ("source",),
                ("criterion-designer",),
                CapabilityName.CHECK_CONFIGURATION,
            ),
        ),
        (criterion,),
        ("discovery-1",),
    )
    state = TaskState.create(
        task_id="task-25",
        goal=plan.task_goal,
        created_at=NOW,
    )
    state = state.transition(TaskStatus.PLANNING, updated_at=NOW)
    state = apply_plan(state, plan, now=NOW)
    return state, plan


def _edit() -> SourceEdit:
    return SourceEdit(PATH, hashlib.sha256(ORIGINAL).hexdigest(), UPDATED)


def _success_write(path: SourcePath) -> OperationResult[None]:
    scope = OperationScope.partial((ResourceRef.from_source_path(path),))
    return OperationResult(
        CapabilityName.WRITE_TEXT,
        OperationStatus.SUCCEEDED,
        0.01,
        scope,
        affected_resources=scope.resources,
    )


def _success_load(scope: OperationScope) -> OperationResult[None]:
    return OperationResult(
        CapabilityName.LOAD_CHANGES,
        OperationStatus.SUCCEEDED,
        0.02,
        scope,
        affected_resources=scope.resources,
        evidence=(
            ToolEvidenceRef(
                "load-native",
                ToolEvidenceKind.NATIVE_RESULT,
                "memory://load-result",
            ),
        ),
    )


def _success_check() -> OperationResult[None]:
    return OperationResult(
        CapabilityName.CHECK_CONFIGURATION,
        OperationStatus.SUCCEEDED,
        0.03,
        OperationScope.full(),
        evidence=(
            ToolEvidenceRef(
                "check-native",
                ToolEvidenceKind.NATIVE_RESULT,
                "memory://check-result",
            ),
        ),
    )


def _failure(
    capability: CapabilityName,
    kind: FailureKind,
    *,
    mutation: ToolMutationState = ToolMutationState.NOT_MUTATED,
    status: OperationStatus = OperationStatus.FAILED,
    retryability: Retryability = Retryability.SAFE,
) -> OperationResult[None]:
    scope = OperationScope.full()
    if capability is CapabilityName.WRITE_TEXT:
        scope = OperationScope.partial((ResourceRef.from_source_path(PATH),))
    elif capability is CapabilityName.LOAD_CHANGES:
        scope = OperationScope.partial((ResourceRef.from_target(_target()),))
    return OperationResult(
        capability,
        status,
        0.04,
        scope,
        diagnostics=(Diagnostic.bounded("E25", f"{kind.value} diagnostic"),),
        failure=OperationFailure(kind, f"{kind.value} failed", retryability, mutation),
    )


def _target() -> ConfigurationTarget:
    return ConfigurationTarget("CommonModule", "Calculation")


async def _execute(
    tools: FakeTools,
    workspace: FakeWorkspace,
) -> ExecutionResult:
    state, plan = _state_and_plan()
    return await CodeExecutor(cast(OneCTools, tools), cast(Workspace, workspace)).execute(
        state,
        plan,
        (_edit(),),
        attempt_id="attempt-1",
        now=NOW,
    )
