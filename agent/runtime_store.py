from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import TypeAlias
from uuid import uuid4

from tools.workspace import SnapshotFile, SnapshotId, WorkspacePath, WorkspaceSnapshot

from ._planner_identity import canonical_plan_digest
from ._planner_types import Plan
from .plan_codec import plan_from_dict, plan_to_dict
from .state import TaskState, TaskStateError, TaskStatus

JsonScalar: TypeAlias = str | int | bool | None
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]
JsonObject: TypeAlias = dict[str, JsonValue]

RUNTIME_MANIFEST_SCHEMA_VERSION = 1
MUTATION_WINDOW_SCHEMA_VERSION = 1
_STATE_FILE = "state.json"
_PLAN_FILE = "plan.json"
_MANIFEST_FILE = "runtime.json"
_MUTATION_WINDOW_FILE = "mutation-window.json"


class RuntimeStoreError(RuntimeError):
    """Durable local runtime state is absent, corrupt, or inconsistent."""


class MutationWindowStatus(StrEnum):
    CLOSED = "closed"
    RECORDED = "recorded"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True, slots=True)
class RuntimeManifest:
    task_id: str
    workspace_id: str
    workspace_root: str
    config_fingerprint: str
    source_origin: str
    source_revision: str
    baseline: WorkspaceSnapshot
    checkpoint: WorkspaceSnapshot
    checkpoint_state_sha256: str
    created_at: str
    updated_at: str
    schema_version: int = RUNTIME_MANIFEST_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != RUNTIME_MANIFEST_SCHEMA_VERSION:
            raise ValueError("unsupported runtime manifest schema version")
        for label, value in (
            ("task_id", self.task_id),
            ("workspace_id", self.workspace_id),
            ("workspace_root", self.workspace_root),
            ("config_fingerprint", self.config_fingerprint),
            ("source_origin", self.source_origin),
            ("source_revision", self.source_revision),
            ("created_at", self.created_at),
            ("updated_at", self.updated_at),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"runtime manifest {label} must be non-empty")
        _require_sha256(self.config_fingerprint, "config_fingerprint")
        _require_sha256(self.checkpoint_state_sha256, "checkpoint_state_sha256")
        if self.baseline.workspace_id != self.workspace_id:
            raise ValueError("runtime baseline belongs to a different workspace")
        if self.checkpoint.workspace_id != self.workspace_id:
            raise ValueError("runtime checkpoint belongs to a different workspace")

    def assert_identity(
        self,
        *,
        task_id: str,
        workspace_id: str,
        workspace_root: Path,
        config_fingerprint: str,
        source_origin: str,
        source_revision: str,
    ) -> None:
        _require_sha256(config_fingerprint, "config_fingerprint")
        expected_root = str(workspace_root.resolve(strict=False))
        actual_root = str(Path(self.workspace_root).resolve(strict=False))
        expected = (
            task_id,
            workspace_id,
            expected_root,
            config_fingerprint,
            source_origin,
            source_revision,
        )
        actual = (
            self.task_id,
            self.workspace_id,
            actual_root,
            self.config_fingerprint,
            self.source_origin,
            self.source_revision,
        )
        if actual != expected:
            raise RuntimeStoreError("runtime identity/configuration changed since task creation")


@dataclass(frozen=True, slots=True)
class MutationWindow:
    task_id: str
    pre_state_sha256: str
    pre_state: TaskState
    pre_checkpoint_id: str
    opened_at: str
    schema_version: int = MUTATION_WINDOW_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != MUTATION_WINDOW_SCHEMA_VERSION:
            raise ValueError("unsupported mutation window schema version")
        if not self.task_id.strip() or not self.opened_at.strip():
            raise ValueError("mutation window requires task_id and opened_at")
        _require_sha256(self.pre_state_sha256, "pre_state_sha256")
        if self.pre_state.task_id != self.task_id:
            raise ValueError("mutation window pre-state belongs to a different task")
        if state_sha256(self.pre_state) != self.pre_state_sha256:
            raise ValueError("mutation window pre-state hash does not match its state")
        _require_sha256(self.pre_checkpoint_id, "pre_checkpoint_id")


class TaskRunStore:
    """Crash-conservative durable store for one local task run."""

    def __init__(self, task_dir: Path) -> None:
        self._task_dir = Path(task_dir).resolve(strict=False)

    @property
    def task_dir(self) -> Path:
        return self._task_dir

    def initialize(self, state: TaskState, manifest: RuntimeManifest) -> None:
        if state.task_id != manifest.task_id:
            raise RuntimeStoreError("initial state and runtime manifest task IDs differ")
        if manifest.checkpoint_state_sha256 != state_sha256(state):
            raise RuntimeStoreError("initial runtime checkpoint is not bound to initial state")
        if manifest.baseline.snapshot_id != manifest.checkpoint.snapshot_id:
            raise RuntimeStoreError("initial runtime checkpoint must equal the task baseline")
        try:
            self._task_dir.mkdir(parents=True, exist_ok=False)
        except FileExistsError as exc:
            raise RuntimeStoreError(f"task directory already exists: {self._task_dir}") from exc
        try:
            self._write_json(_STATE_FILE, state.to_dict())
            self._write_json(_MANIFEST_FILE, _manifest_to_dict(manifest))
        except BaseException as exc:
            for name in (_STATE_FILE, _MANIFEST_FILE):
                try:
                    (self._task_dir / name).unlink(missing_ok=True)
                except OSError as cleanup_exc:
                    exc.add_note(
                        f"partial runtime initialization cleanup failed for {name}: "
                        f"{type(cleanup_exc).__name__}"
                    )
            try:
                self._task_dir.rmdir()
            except OSError as cleanup_exc:
                exc.add_note(
                    "partial runtime task-directory cleanup failed: "
                    f"{type(cleanup_exc).__name__}"
                )
            raise

    def load_state(self) -> TaskState:
        payload = self._read_json(_STATE_FILE)
        try:
            return TaskState.from_dict(payload)
        except (TaskStateError, TypeError, ValueError) as exc:
            raise RuntimeStoreError(f"persisted task state is invalid: {exc}") from exc

    def save_state(self, state: TaskState) -> str:
        manifest = self.load_manifest()
        if state.task_id != manifest.task_id:
            raise RuntimeStoreError("refusing to persist state for a different task")
        self._write_json(_STATE_FILE, state.to_dict())
        return state_sha256(state)

    def load_plan(self) -> Plan | None:
        path = self._task_dir / _PLAN_FILE
        if not os.path.lexists(path):
            return None
        payload = self._read_json(_PLAN_FILE)
        try:
            plan = plan_from_dict(payload)
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError(f"persisted executable plan is invalid: {exc}") from exc
        state = self.load_state()
        if plan.task_id != state.task_id or plan.task_goal != state.goal:
            raise RuntimeStoreError("persisted plan is bound to a different task")
        _assert_plan_state_binding(state, plan)
        return plan

    def save_plan(self, plan: Plan) -> str:
        manifest = self.load_manifest()
        state = self.load_state()
        if (
            plan.task_id != manifest.task_id
            or plan.task_id != state.task_id
            or plan.task_goal != state.goal
        ):
            raise RuntimeStoreError("refusing to persist plan for a different task")
        self._write_json(_PLAN_FILE, plan_to_dict(plan))
        return canonical_plan_digest(plan)

    def load_manifest(self) -> RuntimeManifest:
        payload = self._read_json(_MANIFEST_FILE)
        try:
            return _manifest_from_dict(payload)
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeStoreError(f"persisted runtime manifest is invalid: {exc}") from exc

    def save_checkpoint(
        self,
        state: TaskState,
        checkpoint: WorkspaceSnapshot,
        *,
        updated_at: str,
    ) -> RuntimeManifest:
        persisted_sha = self._persisted_state_sha256()
        expected_sha = state_sha256(state)
        if persisted_sha != expected_sha:
            raise RuntimeStoreError("checkpoint state is not the durably persisted task state")
        manifest = self.load_manifest()
        if checkpoint.workspace_id != manifest.workspace_id:
            raise RuntimeStoreError("checkpoint belongs to a different workspace")
        updated = replace(
            manifest,
            checkpoint=checkpoint,
            checkpoint_state_sha256=expected_sha,
            updated_at=updated_at,
        )
        self._write_json(_MANIFEST_FILE, _manifest_to_dict(updated))
        return updated

    def open_mutation_window(self, state: TaskState, *, opened_at: str) -> MutationWindow:
        if os.path.lexists(self._task_dir / _MUTATION_WINDOW_FILE):
            raise RuntimeStoreError("mutation window is already open")
        persisted_sha = self._persisted_state_sha256()
        expected_sha = state_sha256(state)
        if persisted_sha != expected_sha:
            raise RuntimeStoreError("mutation window requires the exact persisted task state")
        manifest = self.load_manifest()
        if manifest.checkpoint_state_sha256 != persisted_sha:
            raise RuntimeStoreError("mutation window requires a checkpoint for the persisted state")
        marker = MutationWindow(
            task_id=state.task_id,
            pre_state_sha256=persisted_sha,
            pre_state=state,
            pre_checkpoint_id=manifest.checkpoint.snapshot_id.value,
            opened_at=opened_at,
        )
        self._write_json(_MUTATION_WINDOW_FILE, _mutation_window_to_dict(marker))
        return marker

    def mutation_window_status(self) -> MutationWindowStatus:
        marker = self.load_mutation_window()
        if marker is None:
            return MutationWindowStatus.CLOSED
        state = self.load_state()
        manifest = self.load_manifest()
        current_sha = state_sha256(state)
        if (
            marker.task_id == state.task_id == manifest.task_id
            and manifest.checkpoint_state_sha256 == current_sha
            and current_sha != marker.pre_state_sha256
        ):
            return MutationWindowStatus.RECORDED
        return MutationWindowStatus.AMBIGUOUS

    def load_mutation_window(self) -> MutationWindow | None:
        path = self._task_dir / _MUTATION_WINDOW_FILE
        if not os.path.lexists(path):
            return None
        payload = self._read_json(_MUTATION_WINDOW_FILE)
        try:
            return _mutation_window_from_dict(payload)
        except (KeyError, TaskStateError, TypeError, ValueError) as exc:
            raise RuntimeStoreError(f"persisted mutation window is invalid: {exc}") from exc

    def close_mutation_window(self) -> None:
        status = self.mutation_window_status()
        if status is MutationWindowStatus.AMBIGUOUS:
            raise RuntimeStoreError("refusing to close an ambiguous mutation window")
        if status is MutationWindowStatus.CLOSED:
            return
        path = self._task_dir / _MUTATION_WINDOW_FILE
        try:
            path.unlink()
        except OSError as exc:
            raise RuntimeStoreError(f"cannot close mutation window: {exc}") from exc

    def _persisted_state_sha256(self) -> str:
        data = self._read_regular(_STATE_FILE)
        return hashlib.sha256(data).hexdigest()

    def _read_json(self, name: str) -> object:
        data = self._read_regular(name)
        try:
            return json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeStoreError(f"{name} is not valid UTF-8 JSON") from exc

    def _read_regular(self, name: str) -> bytes:
        path = self._task_dir / name
        try:
            info = path.lstat()
        except OSError as exc:
            raise RuntimeStoreError(f"runtime file is unavailable: {name}: {exc}") from exc
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeStoreError(f"runtime file must be regular: {name}")
        try:
            return path.read_bytes()
        except OSError as exc:
            raise RuntimeStoreError(f"cannot read runtime file {name}: {exc}") from exc

    def _write_json(self, name: str, payload: object) -> None:
        data = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        path = self._task_dir / name
        temp = self._task_dir / f".{name}.{uuid4().hex}.tmp"
        try:
            with temp.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        except OSError as exc:
            raise RuntimeStoreError(f"cannot persist runtime file {name}: {exc}") from exc
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


def state_sha256(state: TaskState) -> str:
    return hashlib.sha256(state.to_json().encode("utf-8")).hexdigest()


def config_fingerprint(payload: object) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _assert_plan_state_binding(state: TaskState, plan: Plan) -> None:
    if not state.plan_revisions:
        if state.status in {TaskStatus.CREATED, TaskStatus.DISCOVERING, TaskStatus.PLANNING}:
            return
        raise RuntimeStoreError("persisted executable phase has no durable plan revision")
    revision = state.plan_revisions[-1]
    if revision.plan_id != plan.plan_id or revision.revision != plan.revision:
        raise RuntimeStoreError("persisted plan does not match the latest durable plan revision")
    digest = canonical_plan_digest(plan)
    evidence_id = f"{plan.plan_id}:canonical-digest"
    if evidence_id not in revision.evidence_ids:
        raise RuntimeStoreError("durable plan revision is missing canonical digest evidence")
    evidence = next((item for item in state.evidence if item.evidence_id == evidence_id), None)
    if evidence is None or evidence.artifact_ref != f"plan-digest:sha256:{digest}":
        raise RuntimeStoreError("persisted plan digest does not match durable TaskState evidence")


def _manifest_to_dict(manifest: RuntimeManifest) -> JsonObject:
    return {
        "schema_version": manifest.schema_version,
        "task_id": manifest.task_id,
        "workspace_id": manifest.workspace_id,
        "workspace_root": manifest.workspace_root,
        "config_fingerprint": manifest.config_fingerprint,
        "source_origin": manifest.source_origin,
        "source_revision": manifest.source_revision,
        "baseline": _snapshot_to_dict(manifest.baseline),
        "checkpoint": _snapshot_to_dict(manifest.checkpoint),
        "checkpoint_state_sha256": manifest.checkpoint_state_sha256,
        "created_at": manifest.created_at,
        "updated_at": manifest.updated_at,
    }


def _manifest_from_dict(value: object) -> RuntimeManifest:
    payload = _object(value, "runtime manifest")
    _exact_keys(
        payload,
        {
            "schema_version",
            "task_id",
            "workspace_id",
            "workspace_root",
            "config_fingerprint",
            "source_origin",
            "source_revision",
            "baseline",
            "checkpoint",
            "checkpoint_state_sha256",
            "created_at",
            "updated_at",
        },
        "runtime manifest",
    )
    return RuntimeManifest(
        task_id=_string(payload, "task_id"),
        workspace_id=_string(payload, "workspace_id"),
        workspace_root=_string(payload, "workspace_root"),
        config_fingerprint=_string(payload, "config_fingerprint"),
        source_origin=_string(payload, "source_origin"),
        source_revision=_string(payload, "source_revision"),
        baseline=_snapshot_from_dict(payload["baseline"]),
        checkpoint=_snapshot_from_dict(payload["checkpoint"]),
        checkpoint_state_sha256=_string(payload, "checkpoint_state_sha256"),
        created_at=_string(payload, "created_at"),
        updated_at=_string(payload, "updated_at"),
        schema_version=_integer(payload, "schema_version"),
    )


def _mutation_window_to_dict(marker: MutationWindow) -> dict[str, object]:
    return {
        "schema_version": marker.schema_version,
        "task_id": marker.task_id,
        "pre_state_sha256": marker.pre_state_sha256,
        "pre_state": marker.pre_state.to_dict(),
        "pre_checkpoint_id": marker.pre_checkpoint_id,
        "opened_at": marker.opened_at,
    }


def _mutation_window_from_dict(value: object) -> MutationWindow:
    payload = _object(value, "mutation window")
    _exact_keys(
        payload,
        {
            "schema_version",
            "task_id",
            "pre_state_sha256",
            "pre_state",
            "pre_checkpoint_id",
            "opened_at",
        },
        "mutation window",
    )
    return MutationWindow(
        task_id=_string(payload, "task_id"),
        pre_state_sha256=_string(payload, "pre_state_sha256"),
        pre_state=TaskState.from_dict(payload["pre_state"]),
        pre_checkpoint_id=_string(payload, "pre_checkpoint_id"),
        opened_at=_string(payload, "opened_at"),
        schema_version=_integer(payload, "schema_version"),
    )


def _snapshot_to_dict(snapshot: WorkspaceSnapshot) -> JsonObject:
    return {
        "snapshot_id": snapshot.snapshot_id.value,
        "workspace_id": snapshot.workspace_id,
        "files": [
            {
                "path": item.path.value,
                "sha256": item.sha256,
                "size": item.size,
            }
            for item in snapshot.files
        ],
    }


def _snapshot_from_dict(value: object) -> WorkspaceSnapshot:
    payload = _object(value, "workspace snapshot")
    _exact_keys(payload, {"snapshot_id", "workspace_id", "files"}, "workspace snapshot")
    files_raw = payload["files"]
    if not isinstance(files_raw, list):
        raise TypeError("workspace snapshot files must be an array")
    files: list[SnapshotFile] = []
    for raw in files_raw:
        item = _object(raw, "workspace snapshot file")
        _exact_keys(item, {"path", "sha256", "size"}, "workspace snapshot file")
        files.append(
            SnapshotFile(
                WorkspacePath(_string(item, "path")),
                _string(item, "sha256"),
                _integer(item, "size"),
            )
        )
    return WorkspaceSnapshot(
        SnapshotId(_string(payload, "snapshot_id")),
        _string(payload, "workspace_id"),
        tuple(files),
    )


def _object(value: object, label: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise TypeError(f"{label} must be an object with string keys")
    return value


def _exact_keys(payload: dict[str, JsonValue], expected: set[str], label: str) -> None:
    actual = set(payload)
    if actual != expected:
        raise ValueError(
            f"{label} keys mismatch; missing={sorted(expected - actual)}; "
            f"extra={sorted(actual - expected)}"
        )


def _string(payload: dict[str, JsonValue], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise TypeError(f"{key} must be a string")
    return value


def _integer(payload: dict[str, JsonValue], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{key} must be an integer")
    return value


def _require_sha256(value: str, label: str) -> None:
    digest = value.casefold()
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError(f"runtime {label} must be a SHA-256 hex digest")


__all__ = [
    "MUTATION_WINDOW_SCHEMA_VERSION",
    "RUNTIME_MANIFEST_SCHEMA_VERSION",
    "MutationWindow",
    "MutationWindowStatus",
    "RuntimeManifest",
    "RuntimeStoreError",
    "TaskRunStore",
    "config_fingerprint",
    "state_sha256",
]