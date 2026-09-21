from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

from agent.report import (
    ModelReportProvenance,
    ToolReportProvenance,
    build_final_report,
    persist_final_report,
)
from agent.state import Blocker, BlockerKind, EvidenceKind, EvidenceRef, TaskStatus
from tests.executor_test_support import NOW, PATH, _state_and_plan
from tools.workspace import ChangeKind, DiffStat, SnapshotId, WorkspaceDiff, WorkspacePath


def _diff(*, patch: str = "secret raw patch") -> WorkspaceDiff:
    return WorkspaceDiff(
        SnapshotId("a" * 64),
        (
            DiffStat(
                WorkspacePath(PATH.value),
                ChangeKind.MODIFIED,
                added_lines=2,
                removed_lines=1,
                before_size=10,
                after_size=20,
            ),
        ),
        patch,
        truncated=False,
    )


def _model() -> ModelReportProvenance:
    return ModelReportProvenance("openai-responses", "gpt-example", "2.48.0")


def _tools() -> tuple[ToolReportProvenance, ...]:
    return (
        ToolReportProvenance(
            "source/read/dump/load",
            "Adam-Rubinstein/1C_mcp",
            "a" * 40,
            backend_id="onec-mcp-source",
            implementation="integrations.onec_mcp.OneCMcpTools",
            capability_digest="b" * 64,
            trust="external",
        ),
        ToolReportProvenance("check/update", "official 1C CLI/Designer"),
    )


def _mapping_keys(value: object) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                yield key
            yield from _mapping_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _mapping_keys(item)


def test_final_report_omits_raw_patch_diagnostics_and_summaries() -> None:
    state, _ = _state_and_plan()
    secret = "api_key=super-secret"
    evidence = EvidenceRef(
        evidence_id="secret-diagnostic-ref",
        kind=EvidenceKind.IMPLEMENTATION,
        source="runtime.test",
        recorded_at=NOW,
        summary=secret,
    )
    state = state.add_evidence(evidence, updated_at=NOW)
    state = state.transition(
        TaskStatus.BLOCKED,
        updated_at=NOW,
        blocker=Blocker(BlockerKind.SAFETY_BOUNDARY, secret, (evidence.evidence_id,)),
    )

    report = build_final_report(state, _diff(patch=secret), _model(), tool_provenance=_tools())
    machine = report.to_json()
    human = report.render_text()
    payload = json.loads(machine)
    public_evidence = next(
        item for item in payload["evidence_refs"] if item["evidence_id"] == evidence.evidence_id
    )

    assert secret not in machine
    assert secret not in human
    assert "patch" not in payload["diff"]
    assert "summary" not in public_evidence
    assert "diagnostic" not in set(_mapping_keys(payload))
    assert payload["blocker"] == {
        "kind": BlockerKind.SAFETY_BOUNDARY.value,
        "evidence_ids": [evidence.evidence_id],
    }
    assert payload["changed_resources"] == [PATH.value]
    assert payload["model_provenance"]["model"] == "gpt-example"
    assert payload["tool_provenance"][0]["provider"] == "Adam-Rubinstein/1C_mcp"
    assert payload["tool_provenance"][0]["backend_id"] == "onec-mcp-source"
    assert payload["tool_provenance"][0]["capability_digest"] == "b" * 64
    assert "backend_id" not in payload["tool_provenance"][1]
    assert "Model: openai-responses/gpt-example" in human
    assert "source/read/dump/load=Adam-Rubinstein/1C_mcp" in human


def test_final_report_runtime_and_terminal_manual_actions() -> None:
    state, _ = _state_and_plan()

    ambiguous_payload = build_final_report(
        state,
        _diff(),
        _model(),
        runtime_blocked=True,
        ambiguous_mutation=True,
    ).to_dict()
    assert ambiguous_payload["verified"] is False
    assert ambiguous_payload["ambiguous_mutation"] is True
    assert "disposable TEST" in str(ambiguous_payload["manual_action"])

    runtime_reason = "workspace content changed outside the durable task lifecycle"
    runtime_report = build_final_report(
        state,
        _diff(),
        _model(),
        runtime_blocked=True,
        runtime_reason=runtime_reason,
    )
    runtime_payload = runtime_report.to_dict()
    assert runtime_payload["runtime_reason"] == runtime_reason
    assert "runtime_reason" in str(runtime_payload["manual_action"])
    assert "Runtime: workspace content changed" in runtime_report.render_text()

    cancelled = state.transition(TaskStatus.CANCELLED, updated_at="2026-08-14T04:01:00Z")
    cancelled_payload = build_final_report(cancelled, _diff(), _model()).to_dict()
    assert cancelled_payload["runtime_reason"] is None
    assert cancelled_payload["manual_action"] == (
        "Start a new task if the cancelled request should be attempted again."
    )
    assert "resume" not in str(cancelled_payload["manual_action"]).casefold()


def test_final_report_persists_machine_readable_json_atomically(tmp_path: Path) -> None:
    state, _ = _state_and_plan()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    report = build_final_report(state, _diff(), _model(), tool_provenance=_tools())

    path = persist_final_report(task_dir, report)

    assert path == task_dir / "final-report.json"
    assert json.loads(path.read_text(encoding="utf-8")) == report.to_dict()
    assert list(task_dir.glob(".final-report.json.*.tmp")) == []
