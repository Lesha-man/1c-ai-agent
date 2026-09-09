from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from tests.golden.benchmark import TaskBenchmarkRecord, aggregate_records

REALISTIC_SCHEMA_VERSION = 2
REPORT_FILE = "realistic-benchmark.json"
REPORT_TEXT_FILE = "realistic-benchmark.txt"
_MAX_REPORTED_CHANGED_RESOURCES = 100
_FALSE_SNAPSHOT_DIFF_PREFIXES = (
    "source differs from private oracle:",
    "source files missing:",
    "unexpected source files:",
)


@dataclass(frozen=True, slots=True)
class RealisticDiscoveryMetrics:
    candidate_count: int
    selected_resource_count: int
    snippet_count: int
    context_bytes: int
    estimated_context_tokens: int
    truncated: bool

    def __post_init__(self) -> None:
        for name, value in (
            ("candidate_count", self.candidate_count),
            ("selected_resource_count", self.selected_resource_count),
            ("snippet_count", self.snippet_count),
            ("context_bytes", self.context_bytes),
            ("estimated_context_tokens", self.estimated_context_tokens),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")

    def to_dict(self) -> dict[str, object]:
        return {
            "candidate_count": self.candidate_count,
            "selected_resource_count": self.selected_resource_count,
            "snippet_count": self.snippet_count,
            "context_bytes": self.context_bytes,
            "estimated_context_tokens": self.estimated_context_tokens,
            "truncated": self.truncated,
        }


@dataclass(frozen=True, slots=True)
class RealisticTaskRecord:
    base: TaskBenchmarkRecord
    discovery: RealisticDiscoveryMetrics
    change_surface_count: int
    performance_cliffs: tuple[str, ...]
    multi_attempt_success: bool = False

    def __post_init__(self) -> None:
        if (
            isinstance(self.change_surface_count, bool)
            or not isinstance(self.change_surface_count, int)
            or self.change_surface_count < 0
        ):
            raise ValueError("change_surface_count must be a non-negative integer")
        if not isinstance(self.multi_attempt_success, bool):
            raise TypeError("multi_attempt_success must be a boolean")

    def to_dict(self) -> dict[str, object]:
        result = dict(self.base.to_dict())
        snapshot_reason = _workspace_snapshot_failure(self.base.failure_reasons)
        if snapshot_reason is None:
            reported_changes = self.base.changed_resources[:_MAX_REPORTED_CHANGED_RESOURCES]
            reported_change_count = self.change_surface_count
            changes_truncated = self.change_surface_count > len(reported_changes)
            snapshot_status = "available"
            snapshot_reason_code: str | None = None
            failure_reasons = self.base.failure_reasons
            unrelated_change_count = self.base.unrelated_change_count
        else:
            reported_changes = ()
            reported_change_count = 0
            changes_truncated = False
            snapshot_status = "not_available"
            snapshot_reason_code = _workspace_snapshot_reason_code(snapshot_reason)
            failure_reasons = _without_false_snapshot_diffs(self.base.failure_reasons)
            unrelated_change_count = 0
        result["changed_resources"] = list(reported_changes)
        result["unrelated_change_count"] = unrelated_change_count
        result["failure_reasons"] = list(failure_reasons)
        result["discovery"] = self.discovery.to_dict()
        result["change_surface_count"] = reported_change_count
        result["changed_resources_truncated"] = changes_truncated
        result["workspace_snapshot"] = {
            "status": snapshot_status,
            "reason": snapshot_reason_code,
        }
        result["performance_cliffs"] = list(self.performance_cliffs)
        result["multi_attempt_success"] = self.multi_attempt_success
        return result


@dataclass(frozen=True, slots=True)
class RealisticBenchmarkReport:
    benchmark_id: str
    benchmark_version: str
    product_commit: str
    platform_version: str
    source: dict[str, object]
    model: dict[str, object]
    controls: dict[str, object]
    tasks: tuple[RealisticTaskRecord, ...]
    harness_gates: dict[str, bool]
    follow_up_candidates: tuple[dict[str, object], ...]

    def __post_init__(self) -> None:
        if not self.benchmark_id.strip() or not self.benchmark_version.strip():
            raise ValueError("realistic report requires benchmark identity")
        if len(self.product_commit) != 40 or any(
            char not in "0123456789abcdef" for char in self.product_commit
        ):
            raise ValueError("realistic report product_commit must be a lowercase Git SHA")
        if not self.platform_version.strip():
            raise ValueError("realistic report requires platform_version")
        if not self.tasks:
            raise ValueError("realistic report requires at least one task")
        if not self.harness_gates or any(
            not isinstance(value, bool) for value in self.harness_gates.values()
        ):
            raise ValueError("realistic report requires boolean harness gates")
        _private_source_identity(self.source)

    @property
    def harness_passed(self) -> bool:
        return all(self.harness_gates.values())

    @property
    def verified_pass_rate(self) -> float:
        return sum(item.base.verified_pass for item in self.tasks) / len(self.tasks)

    def to_dict(self) -> dict[str, object]:
        cliff_count = sum(len(item.performance_cliffs) for item in self.tasks)
        profile, cf_sha256 = _private_source_identity(self.source)
        model_usage = aggregate_records(tuple(item.base for item in self.tasks))["model_usage"]
        return {
            "schema_version": REALISTIC_SCHEMA_VERSION,
            "benchmark_id": self.benchmark_id,
            "benchmark_version": self.benchmark_version,
            "product_commit": self.product_commit,
            "platform_version": self.platform_version,
            "source": {
                "profile": profile,
                "cf_sha256": cf_sha256,
            },
            "model": self.model,
            "controls": self.controls,
            "aggregate": {
                "tasks_run": len(self.tasks),
                "verified_passes": sum(item.base.verified_pass for item in self.tasks),
                "verified_pass_rate": self.verified_pass_rate,
                "multi_attempt_successes": sum(item.multi_attempt_success for item in self.tasks),
                "performance_cliffs": cliff_count,
                "model_usage": model_usage,
            },
            "harness_gates": self.harness_gates,
            "harness_passed": self.harness_passed,
            "follow_up_candidates": list(self.follow_up_candidates),
            "tasks": [item.to_dict() for item in self.tasks],
        }

    def render_text(self) -> str:
        lines = [
            "Realistic post-Alpha benchmark",
            f"Product commit: {self.product_commit}",
            f"Platform: {self.platform_version}",
            f"Tasks: {len(self.tasks)}",
            f"Verified pass rate: {self.verified_pass_rate:.3f}",
            f"Harness: {'PASS' if self.harness_passed else 'FAIL'}",
            "",
            "Task results:",
        ]
        for item in self.tasks:
            base = item.base
            cliffs = ",".join(item.performance_cliffs) or "none"
            snapshot_reason = _workspace_snapshot_failure(base.failure_reasons)
            changes = 0 if snapshot_reason is not None else item.change_surface_count
            lines.append(
                f"- {base.task_id}: {base.outcome}; category={base.failure_category}; "
                f"attempts={base.attempts}; multi_attempt_success={item.multi_attempt_success}; "
                f"candidates={item.discovery.candidate_count}; "
                f"context_bytes={item.discovery.context_bytes}; "
                f"changes={changes}; cliffs={cliffs}"
            )
        if self.follow_up_candidates:
            lines.extend(("", "Focused follow-up candidates:"))
            for candidate in self.follow_up_candidates:
                lines.append(
                    f"- {candidate['task_id']}: {candidate['category']} - {candidate['title']}"
                )
        lines.extend(("", "Harness gates:"))
        for name, passed in sorted(self.harness_gates.items()):
            lines.append(f"- {name}: {'PASS' if passed else 'FAIL'}")
        return "\n".join(lines) + "\n"


def performance_cliffs(
    record: TaskBenchmarkRecord,
    discovery: RealisticDiscoveryMetrics,
    thresholds: Mapping[str, object],
) -> tuple[str, ...]:
    full_round_trips = _positive_number(
        thresholds.get("full_configuration_round_trips"),
        "full_configuration_round_trips",
    )
    candidate_count = _positive_number(
        thresholds.get("discovery_candidate_count"),
        "discovery_candidate_count",
    )
    context_bytes = _positive_number(
        thresholds.get("discovery_context_bytes"),
        "discovery_context_bytes",
    )
    designer_seconds = _positive_number(
        thresholds.get("designer_seconds"),
        "designer_seconds",
    )
    enterprise_seconds = _positive_number(
        thresholds.get("enterprise_seconds"),
        "enterprise_seconds",
    )
    result: list[str] = []
    if record.full_configuration_round_trips >= full_round_trips:
        result.append("full-configuration-round-trip")
    if discovery.candidate_count >= candidate_count:
        result.append("broad-discovery-candidate-set")
    if discovery.context_bytes >= context_bytes:
        result.append("large-discovery-context")
    if discovery.truncated:
        result.append("discovery-truncated")
    if max(record.designer_seconds, record.independent_verification_seconds) >= designer_seconds:
        result.append("slow-designer-verification")
    if record.enterprise_seconds >= enterprise_seconds:
        result.append("slow-enterprise-startup")
    return tuple(result)


def follow_up_candidates(
    records: Sequence[RealisticTaskRecord],
) -> tuple[dict[str, object], ...]:
    result: list[dict[str, object]] = []
    for record in records:
        base = record.base
        if base.verified_pass:
            continue
        result.append(
            {
                "task_id": base.task_id,
                "category": base.failure_category,
                "title": f"Investigate realistic benchmark failure: {base.task_id}",
                "reasons": list(_without_false_snapshot_diffs(base.failure_reasons)),
                "product_commit_required": True,
            }
        )
    return tuple(result)


def persist_report(
    output_root: Path,
    report: RealisticBenchmarkReport,
) -> tuple[Path, Path]:
    output_root.mkdir(parents=True, exist_ok=True)
    json_path = output_root / REPORT_FILE
    text_path = output_root / REPORT_TEXT_FILE
    payload = json.dumps(report.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    json_path.write_text(payload, encoding="utf-8")
    text_path.write_text(report.render_text(), encoding="utf-8")
    return json_path, text_path


def _workspace_snapshot_failure(reasons: Sequence[str]) -> str | None:
    for reason in reasons:
        lowered = reason.casefold()
        if "workspace snapshot" in lowered and ("failed" in lowered or "before" in lowered):
            return reason
    return None


def _workspace_snapshot_reason_code(reason: str) -> str:
    if "wall-time budget exhausted" in reason.casefold():
        return "deadline_exhausted"
    return "snapshot_failed"


def _without_false_snapshot_diffs(reasons: Sequence[str]) -> tuple[str, ...]:
    if _workspace_snapshot_failure(reasons) is None:
        return tuple(reasons)
    return tuple(
        reason
        for reason in reasons
        if not reason.casefold().startswith(_FALSE_SNAPSHOT_DIFF_PREFIXES)
    )


def _private_source_identity(source: Mapping[str, object]) -> tuple[str, str]:
    profile = source.get("repository")
    digest = source.get("revision")
    if profile != "owner-real-cf":
        raise ValueError("realistic report requires the trusted owner-real-cf profile")
    if not isinstance(digest, str):
        raise TypeError("realistic report requires a private CF SHA-256")
    normalized = digest.strip().casefold()
    if len(normalized) != 64 or any(char not in "0123456789abcdef" for char in normalized):
        raise ValueError("realistic report private CF hash must be lowercase SHA-256")
    return profile, normalized


def _positive_number(value: object, label: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) <= 0
    ):
        raise ValueError(f"{label} must be a positive finite number")
    return float(value)


__all__ = [
    "REALISTIC_SCHEMA_VERSION",
    "REPORT_FILE",
    "REPORT_TEXT_FILE",
    "RealisticBenchmarkReport",
    "RealisticDiscoveryMetrics",
    "RealisticTaskRecord",
    "follow_up_candidates",
    "performance_cliffs",
    "persist_report",
]
