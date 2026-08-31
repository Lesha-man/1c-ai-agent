from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import cast

import pytest

from agent.final_review import FinalReviewDecision
from agent.final_review_runtime import FinalReviewer, FinalReviewGate
from integrations.resumable_workspace import ResumableFilesystemWorkspace
from tests.executor_test_support import NOW, ORIGINAL, PATH, UPDATED
from tests.test_final_review_gate import _verified_candidate
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ContextSegmentKind,
    ModelControls,
    ModelFinishReason,
    ModelRequest,
    ModelTurnResult,
    RawModelResponse,
    normalize_response,
)
from tools.workspace import Workspace, WorkspacePath


class _CountingWorkspace(ResumableFilesystemWorkspace):
    def __init__(self, workspace_root: Path, *, state_root: Path) -> None:
        self.exact_scans = 0
        self.metadata_scans = 0
        super().__init__(workspace_root, state_root=state_root)

    def _scan_current(
        self,
        *,
        include_bytes: bool,
    ) -> dict[WorkspacePath, tuple[str, int, bytes]]:
        self.exact_scans += 1
        return super()._scan_current(include_bytes=include_bytes)

    def _scan_metadata_shape(
        self,
    ) -> dict[WorkspacePath, tuple[int, int, int, int, int]]:
        self.metadata_scans += 1
        return super()._scan_metadata_shape()


class _PassReviewModel:
    def __init__(self, *, mutate: Workspace | None = None) -> None:
        self._mutate = mutate

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        state = next(
            item for item in request.segments if item.kind is ContextSegmentKind.TASK_STATE
        )
        fingerprint = json.loads(state.content)["candidate_fingerprint"]
        if self._mutate is not None:
            self._mutate.write_bytes(
                WorkspacePath(PATH.value),
                b"Procedure Calculation()\n    Result = 99;\nEndProcedure\n",
            )
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(
                    {
                        "decision": "pass",
                        "candidate_fingerprint": fingerprint,
                        "reason": "scripted final review",
                        "findings": [],
                    }
                ),
            ),
            duration_seconds=0.0,
        )


class _SameSizeExternalMutationPassReviewModel:
    def __init__(self, workspace: ResumableFilesystemWorkspace) -> None:
        self._workspace = workspace

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        state = next(
            item for item in request.segments if item.kind is ContextSegmentKind.TASK_STATE
        )
        fingerprint = json.loads(state.content)["candidate_fingerprint"]
        target = self._workspace.root.joinpath(*WorkspacePath(PATH.value).parts)
        before = target.stat()
        original = target.read_bytes()
        changed = original.replace(b"Result", b"ResulX", 1)
        assert changed != original and len(changed) == len(original)
        await asyncio.sleep(0.02)
        with target.open("r+b") as stream:
            stream.write(changed)
            stream.flush()
            os.fsync(stream.fileno())
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = target.stat()
        assert after.st_size == before.st_size
        assert after.st_mtime_ns == before.st_mtime_ns
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(
                    {
                        "decision": "pass",
                        "candidate_fingerprint": fingerprint,
                        "reason": "scripted final review",
                        "findings": [],
                    }
                ),
            ),
            duration_seconds=0.0,
        )


def _candidate_workspace(tmp_path: Path) -> _CountingWorkspace:
    source = tmp_path / "source"
    source.mkdir()
    target = source.joinpath(*WorkspacePath(PATH.value).parts)
    target.parent.mkdir(parents=True)
    target.write_bytes(ORIGINAL)
    workspace = _CountingWorkspace(source, state_root=tmp_path / "state")
    workspace.create_task_baseline()
    workspace.write_bytes(WorkspacePath(PATH.value), UPDATED.encode())
    return workspace


@pytest.mark.asyncio
async def test_resumable_final_review_uses_one_exact_candidate_scan(tmp_path: Path) -> None:
    _, plan, report = await _verified_candidate()
    workspace = _candidate_workspace(tmp_path)
    exact_before = workspace.exact_scans
    metadata_before = workspace.metadata_scans
    try:
        result = await FinalReviewGate(
            cast(Workspace, workspace),
            FinalReviewer(_PassReviewModel()),
            mutation_target="base_configuration",
        ).run(report.state, plan, report, now=NOW)

        assert result.report.completed
        assert workspace.exact_scans == exact_before + 1
        assert workspace.metadata_scans == metadata_before + 4
    finally:
        workspace.cleanup()


@pytest.mark.asyncio
async def test_resumable_final_review_metadata_change_invalidates_stale_pass(
    tmp_path: Path,
) -> None:
    _, plan, report = await _verified_candidate()
    workspace = _candidate_workspace(tmp_path)
    exact_before = workspace.exact_scans
    try:
        result = await FinalReviewGate(
            cast(Workspace, workspace),
            FinalReviewer(_PassReviewModel(mutate=cast(Workspace, workspace))),
            mutation_target="base_configuration",
        ).run(report.state, plan, report, now=NOW)

        assert not result.report.completed
        assert result.review.decision is FinalReviewDecision.BLOCKED
        assert "changed while review was running" in result.review.reason
        assert workspace.exact_scans == exact_before + 1
    finally:
        workspace.cleanup()


@pytest.mark.asyncio
async def test_resumable_final_review_detects_same_size_drift_with_restored_mtime(
    tmp_path: Path,
) -> None:
    _, plan, report = await _verified_candidate()
    workspace = _candidate_workspace(tmp_path)
    exact_before = workspace.exact_scans
    try:
        result = await FinalReviewGate(
            cast(Workspace, workspace),
            FinalReviewer(_SameSizeExternalMutationPassReviewModel(workspace)),
            mutation_target="base_configuration",
        ).run(report.state, plan, report, now=NOW)

        assert not result.report.completed
        assert result.review.decision is FinalReviewDecision.BLOCKED
        assert "changed while review was running" in result.review.reason
        assert workspace.exact_scans == exact_before + 1
    finally:
        workspace.cleanup()


def test_snapshot_diff_matches_exact_source_diff(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    target = source / "module.bsl"
    deleted = source / "deleted.bsl"
    target.write_bytes(b"Procedure A()\nEndProcedure\n")
    deleted.write_bytes(b"Procedure Deleted()\nEndProcedure\n")
    workspace = ResumableFilesystemWorkspace(source, state_root=tmp_path / "state")
    try:
        baseline = workspace.create_task_baseline()
        target.write_bytes(b"Procedure A()\n    X = 1;\nEndProcedure\n")
        deleted.unlink()
        (source / "added.bsl").write_bytes(b"Procedure Added()\nEndProcedure\n")

        snapshot_diff, current = workspace.diff_with_current_snapshot(baseline)
        exact_diff = workspace.diff(baseline)

        assert current.snapshot_id != baseline.snapshot_id
        assert snapshot_diff == exact_diff
    finally:
        workspace.cleanup()


def test_unstable_exact_capture_does_not_publish_quick_observation(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    module = source / "module.bsl"
    module.write_bytes(b"Procedure A()\nEndProcedure\n")

    class _UnstableWorkspace(ResumableFilesystemWorkspace):
        mutate_after_scan = False

        def _scan_current(
            self,
            *,
            include_bytes: bool,
        ) -> dict[WorkspacePath, tuple[str, int, bytes]]:
            observed = super()._scan_current(include_bytes=include_bytes)
            if self.mutate_after_scan:
                info = module.stat()
                os.utime(module, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))
            return observed

    workspace = _UnstableWorkspace(source, state_root=tmp_path / "state")
    try:
        workspace.create_task_baseline()
        workspace.mutate_after_scan = True
        unstable = workspace.create_attempt_snapshot()

        assert workspace.quick_snapshot_matches(unstable) is None
    finally:
        workspace.cleanup()
