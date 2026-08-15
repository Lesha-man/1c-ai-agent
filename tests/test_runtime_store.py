from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent.runtime_store import (
    MutationWindowStatus,
    RuntimeManifest,
    RuntimeStoreError,
    TaskRunStore,
    config_fingerprint,
    state_sha256,
)
from agent.state import EvidenceKind, EvidenceRef
from tests.executor_test_support import _state_and_plan
from tools.workspace import SnapshotFile, SnapshotId, WorkspacePath, WorkspaceSnapshot


def _snapshot(workspace_id: str = "workspace-1", *, digest: str = "a") -> WorkspaceSnapshot:
    return WorkspaceSnapshot(
        SnapshotId(digest * 64),
        workspace_id,
        (
            SnapshotFile(
                WorkspacePath("Catalogs/Items/Ext/ManagerModule.bsl"),
                "b" * 64,
                42,
            ),
        ),
    )


def _manifest(task_id: str, state_sha: str, root: Path) -> RuntimeManifest:
    baseline = _snapshot()
    return RuntimeManifest(
        task_id=task_id,
        workspace_id="workspace-1",
        workspace_root=str(root.resolve()),
        config_fingerprint=config_fingerprint({"provider": "openai", "model": "example"}),
        source_origin="fixture",
        source_revision="revision-1",
        baseline=baseline,
        checkpoint=baseline,
        checkpoint_state_sha256=state_sha,
        created_at="2026-08-15T11:00:00+00:00",
        updated_at="2026-08-15T11:00:00+00:00",
    )


def test_runtime_store_round_trips_state_plan_and_manifest(tmp_path: Path) -> None:
    state, plan = _state_and_plan()
    store = TaskRunStore(tmp_path / "task-1")
    manifest = _manifest(state.task_id, state_sha256(state), tmp_path)

    store.initialize(state, manifest)
    digest = store.save_plan(plan)

    assert store.load_state() == state
    assert store.load_plan() == plan
    assert store.load_manifest() == manifest
    assert len(digest) == 64


def test_open_mutation_window_is_ambiguous_until_post_state_checkpoint(tmp_path: Path) -> None:
    state, _ = _state_and_plan()
    store = TaskRunStore(tmp_path / "task-1")
    store.initialize(state, _manifest(state.task_id, state_sha256(state), tmp_path))

    store.open_mutation_window(state, opened_at="2026-08-15T11:01:00+00:00")

    assert store.mutation_window_status() is MutationWindowStatus.AMBIGUOUS

    evidence = EvidenceRef(
        evidence_id="runtime-post-call",
        kind=EvidenceKind.IMPLEMENTATION,
        source="runtime.test",
        recorded_at="2026-08-15T11:02:00+00:00",
        summary="orchestrator result was durably recorded",
    )
    updated = state.add_evidence(evidence, updated_at="2026-08-15T11:02:00+00:00")
    store.save_state(updated)

    marker = store.load_mutation_window()
    assert marker is not None
    assert marker.pre_state == state
    assert store.mutation_window_status() is MutationWindowStatus.AMBIGUOUS

    store.save_checkpoint(
        updated,
        _snapshot(digest="c"),
        updated_at="2026-08-15T11:02:00+00:00",
    )

    assert store.mutation_window_status() is MutationWindowStatus.RECORDED
    store.close_mutation_window()
    assert store.mutation_window_status() is MutationWindowStatus.CLOSED


def test_runtime_store_refuses_to_close_crash_ambiguous_window(tmp_path: Path) -> None:
    state, _ = _state_and_plan()
    store = TaskRunStore(tmp_path / "task-1")
    store.initialize(state, _manifest(state.task_id, state_sha256(state), tmp_path))
    store.open_mutation_window(state, opened_at="2026-08-15T11:01:00+00:00")

    with pytest.raises(RuntimeStoreError, match="ambiguous mutation window"):
        store.close_mutation_window()


def test_runtime_manifest_rejects_config_or_workspace_drift(tmp_path: Path) -> None:
    state, _ = _state_and_plan()
    manifest = _manifest(state.task_id, state_sha256(state), tmp_path)

    with pytest.raises(RuntimeStoreError, match="changed since task creation"):
        manifest.assert_identity(
            task_id=state.task_id,
            workspace_id="workspace-1",
            workspace_root=tmp_path,
            config_fingerprint=config_fingerprint({"provider": "openai", "model": "changed"}),
            source_origin="fixture",
            source_revision="revision-1",
        )


def test_runtime_store_rejects_manifest_unknown_fields(tmp_path: Path) -> None:
    state, _ = _state_and_plan()
    store = TaskRunStore(tmp_path / "task-1")
    store.initialize(state, _manifest(state.task_id, state_sha256(state), tmp_path))
    manifest_path = store.task_dir / "runtime.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload["api_key"] = "must-not-be-persisted"
    manifest_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(RuntimeStoreError, match="keys mismatch"):
        store.load_manifest()


def test_runtime_store_rejects_plan_content_not_bound_to_state_digest(tmp_path: Path) -> None:
    state, plan = _state_and_plan()
    store = TaskRunStore(tmp_path / "task-1")
    store.initialize(state, _manifest(state.task_id, state_sha256(state), tmp_path))
    store.save_plan(plan)
    plan_path = store.task_dir / "plan.json"
    payload = json.loads(plan_path.read_text(encoding="utf-8"))
    payload["rationale"] = "forged same-task executable plan"
    plan_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(RuntimeStoreError, match="digest does not match"):
        store.load_plan()
