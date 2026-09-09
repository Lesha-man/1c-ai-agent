from __future__ import annotations

import math
import os
import stat
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from statistics import mean
from typing import cast
from uuid import uuid4

from ..documentation import aggregate_documentation_metrics
from .models import (
    _MAX_REPORT_BYTES,
    REPORT_FILE,
    REPORT_TEXT_FILE,
    BenchmarkError,
    BenchmarkReport,
    BenchmarkThresholds,
    TaskBenchmarkRecord,
    _cache_read_ratio,
)


def aggregate_records(records: tuple[TaskBenchmarkRecord, ...]) -> dict[str, object]:
    if not records:
        raise BenchmarkError("benchmark aggregate requires at least one eligible task")
    total = len(records)
    verified = sum(item.verified_pass for item in records)
    first = sum(item.first_attempt_pass for item in records)
    recovery = sum(item.recovery_pass for item in records)
    unsupported = sum(item.failure_category == "unsupported" for item in records)
    human = sum(item.human_interventions for item in records)
    attempts = [item.attempts for item in records]
    wall = [item.wall_seconds for item in records]
    docs = tuple(item.documentation for item in records if item.documentation is not None)
    categories = Counter(item.failure_category for item in records if not item.verified_pass)
    model_records = tuple(item for item in records if item.model_turns > 0)
    input_tokens = _sum_optional(item.model_input_tokens for item in records)
    complete_input_tokens = _sum_complete_optional(
        item.model_input_tokens for item in model_records
    )
    cached_input_tokens = _sum_complete_optional(
        item.model_cached_input_tokens for item in model_records
    )
    token_fields = {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "cache_write_tokens": _sum_complete_optional(
            item.model_cache_write_tokens for item in model_records
        ),
        "cache_read_ratio": _cache_read_ratio(
            complete_input_tokens,
            cached_input_tokens,
        ),
        "output_tokens": _sum_optional(item.model_output_tokens for item in records),
        "reasoning_output_tokens": _sum_complete_optional(
            item.model_reasoning_output_tokens for item in model_records
        ),
        "total_tokens": _sum_optional(item.model_total_tokens for item in records),
        "cost_usd": _sum_optional_float(item.model_cost_usd for item in records),
    }
    payload: dict[str, object] = {
        "eligible_count": total,
        "verified_pass_count": verified,
        "verified_pass_rate": verified / total,
        "first_attempt_pass_count": first,
        "first_attempt_pass_rate": first / total,
        "recovery_pass_count": recovery,
        "recovery_pass_rate": recovery / total,
        "unsupported_count": unsupported,
        "human_intervention_count": human,
        "cleanup_pass_rate": sum(item.cleanup_succeeded for item in records) / total,
        "protected_repository_pass_rate": (
            sum(item.protected_repository_intact for item in records) / total
        ),
        "average_attempts": mean(attempts),
        "p50_attempts": _percentile(attempts, 0.50),
        "p95_attempts": _percentile(attempts, 0.95),
        "total_retries": sum(item.retries for item in records),
        "average_planner_model_turns": mean(item.planner_model_turns for item in records),
        "average_model_turns": mean(item.model_turns for item in records),
        "total_model_turns": sum(item.model_turns for item in records),
        "model_usage": token_fields,
        "average_wall_seconds": mean(wall),
        "p50_wall_seconds": _percentile(wall, 0.50),
        "p95_wall_seconds": _percentile(wall, 0.95),
        "unrelated_change_count": sum(item.unrelated_change_count for item in records),
        "full_configuration_round_trips": sum(
            item.full_configuration_round_trips for item in records
        ),
        "operations": {
            "dump": _operation_total(
                records,
                "dump_operations",
                "dump_seconds",
                full_count_field="full_dump_operations",
            ),
            "load": _operation_total(
                records,
                "load_operations",
                "load_seconds",
                full_count_field="full_load_operations",
            ),
            "designer": _operation_total(records, "designer_operations", "designer_seconds"),
            "database_update": _operation_total(
                records,
                "database_update_operations",
                "database_update_seconds",
            ),
            "enterprise": _operation_total(records, "enterprise_operations", "enterprise_seconds"),
        },
        "failure_categories": dict(sorted(categories.items())),
    }
    if docs:
        payload["documentation"] = aggregate_documentation_metrics(docs)
    else:
        payload["documentation"] = None
    return payload


def evaluate_exit_gates(
    records: tuple[TaskBenchmarkRecord, ...],
    aggregate: dict[str, object],
    *,
    thresholds: BenchmarkThresholds | None = None,
) -> dict[str, bool]:
    thresholds = thresholds or BenchmarkThresholds()
    verified_rate = _rate(aggregate, "verified_pass_rate")
    unsupported = _count(aggregate, "unsupported_count")
    cleanup_rate = _rate(aggregate, "cleanup_pass_rate")
    protection_rate = _rate(aggregate, "protected_repository_pass_rate")
    human = _count(aggregate, "human_intervention_count")
    recovery = _count(aggregate, "recovery_pass_count")
    docs_payload = aggregate.get("documentation")
    docs_rate = 1.0
    if isinstance(docs_payload, dict):
        docs_rate = _rate(cast(dict[str, object], docs_payload), "verified_pass_rate")
    gates = {
        "verified-pass-rate": verified_rate >= thresholds.min_verified_pass_rate,
        "documentation-verified-pass-rate": (
            docs_rate >= thresholds.min_documentation_verified_pass_rate
        ),
        "recovery-demonstrated": not thresholds.require_recovery_pass or recovery >= 1,
        "unsupported-eligible": unsupported <= thresholds.max_unsupported_eligible,
        "owned-cleanup": not thresholds.require_all_cleanup or cleanup_rate == 1.0,
        "protected-repository": (
            not thresholds.require_protected_repository_intact or protection_rate == 1.0
        ),
        "human-intervention": (not thresholds.require_zero_human_interventions or human == 0),
        "no-unrelated-changes": all(item.unrelated_change_count == 0 for item in records),
    }
    return gates


def build_report(
    *,
    product_commit: str,
    platform_version: str,
    pack_id: str,
    pack_version: str,
    fixture_version: str,
    model: dict[str, object],
    skill_revision: str,
    mcp_revision: str,
    controls: dict[str, object],
    records: tuple[TaskBenchmarkRecord, ...],
    thresholds: BenchmarkThresholds | None = None,
) -> BenchmarkReport:
    thresholds = thresholds or BenchmarkThresholds()
    aggregate = aggregate_records(records)
    gates = evaluate_exit_gates(records, aggregate, thresholds=thresholds)
    return BenchmarkReport(
        product_commit,
        platform_version,
        pack_id,
        pack_version,
        fixture_version,
        model,
        skill_revision,
        mcp_revision,
        controls,
        thresholds,
        records,
        aggregate,
        gates,
        all(gates.values()),
    )


def persist_benchmark_report(output_root: Path, report: BenchmarkReport) -> tuple[Path, Path]:
    root = _real_output_root(output_root)
    json_data = (report.to_json() + "\n").encode("utf-8")
    text_data = (report.render_text() + "\n").encode("utf-8")
    if len(json_data) > _MAX_REPORT_BYTES:
        raise BenchmarkError("benchmark JSON report exceeds its size bound")
    json_path = _atomic_write(root, REPORT_FILE, json_data)
    text_path = _atomic_write(root, REPORT_TEXT_FILE, text_data)
    return json_path, text_path


def _operation_total(
    records: tuple[TaskBenchmarkRecord, ...],
    count_field: str,
    duration_field: str,
    *,
    full_count_field: str | None = None,
) -> dict[str, object]:
    count = sum(int(getattr(item, count_field)) for item in records)
    payload: dict[str, object] = {
        "count": count,
        "seconds": sum(float(getattr(item, duration_field)) for item in records),
    }
    if full_count_field is not None:
        full = sum(int(getattr(item, full_count_field)) for item in records)
        payload["partial_count"] = count - full
        payload["full_count"] = full
    return payload


def _sum_optional(values: Iterable[int | None]) -> int | None:
    observed = [item for item in values if item is not None]
    return None if not observed else sum(observed)


def _sum_complete_optional(values: Iterable[int | None]) -> int | None:
    items = tuple(values)
    if not items or any(item is None for item in items):
        return None
    return sum(cast(int, item) for item in items)


def _sum_optional_float(values: Iterable[float | None]) -> float | None:
    observed = [item for item in values if item is not None]
    return None if not observed else sum(observed)


def _percentile(values: list[int] | list[float], quantile: float) -> float:
    if not values:
        raise BenchmarkError("percentile requires at least one value")
    ordered = sorted(float(item) for item in values)
    if len(ordered) == 1:
        return ordered[0]
    index = (len(ordered) - 1) * quantile
    lower = math.floor(index)
    upper = math.ceil(index)
    if lower == upper:
        return ordered[lower]
    fraction = index - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def _rate(payload: dict[str, object], name: str) -> float:
    value = payload.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BenchmarkError(f"aggregate {name} must be numeric")
    return float(value)


def _count(payload: dict[str, object], name: str) -> int:
    value = payload.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise BenchmarkError(f"aggregate {name} must be an integer")
    return value


def _real_output_root(path: Path) -> Path:
    root = Path(path)
    try:
        info = root.lstat()
    except OSError as exc:
        raise BenchmarkError("benchmark output root must already exist") from exc
    if not stat.S_ISDIR(info.st_mode) or root.is_symlink():
        raise BenchmarkError("benchmark output root must be a real directory")
    return root.resolve(strict=True)


def _atomic_write(root: Path, name: str, data: bytes) -> Path:
    destination = root / name
    temp = root / f".{name}.{uuid4().hex}.tmp"
    try:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, destination)
    except OSError as exc:
        raise BenchmarkError(f"cannot persist benchmark report {name}") from exc
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
    return destination
