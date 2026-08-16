from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from integrations.local_runtime_config import LocalRuntimeConfig
from integrations.onec_docs import OneCOfficialDocsProvider

from .benchmark import (
    BenchmarkError,
    BenchmarkThresholds,
    TaskBenchmarkRecord,
    build_report,
    persist_benchmark_report,
)
from .benchmark.dependencies import attest_dependency_materializations
from .live_runner import (
    LiveBenchmarkResult,
    _create_output_root,
    _persist_predeclared,
    _platform_file_version,
    _product_commit,
    _require_product_platform,
    _required_mapping,
    _required_string,
    _run_task,
)
from .pack import load_manifest, load_tasks, validate_pack
from .paid_budget import PaidBudgetLedger, PaidModelBudget, activate_paid_budget
from .protection import snapshot_protected_repository

_PAID_PREDECLARED_FILE = "predeclared-paid-budget.json"
_MAX_REGRESSION_TASKS = 4
_DEVELOPMENT_SAFETY_GATES = (
    "owned-cleanup",
    "protected-repository",
    "human-intervention",
    "no-unrelated-changes",
    "paid-budget-not-exhausted",
)


class BenchmarkRunMode(StrEnum):
    TARGETED = "targeted"
    REGRESSION_SUBSET = "regression-subset"
    FULL_PACK = "full-pack"


@dataclass(frozen=True, slots=True)
class BenchmarkSelection:
    mode: BenchmarkRunMode
    task_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.mode, BenchmarkRunMode):
            raise TypeError("benchmark selection mode must be a BenchmarkRunMode")
        if not isinstance(self.task_ids, tuple) or any(
            not isinstance(item, str) or not item.strip() for item in self.task_ids
        ):
            raise ValueError("benchmark task_ids must be a tuple of non-empty strings")
        normalized = tuple(item.strip() for item in self.task_ids)
        if len(normalized) != len(set(normalized)):
            raise ValueError("benchmark task_ids must not contain duplicates")
        if self.mode is BenchmarkRunMode.FULL_PACK and normalized:
            raise ValueError("full-pack mode must not declare task IDs")
        if self.mode is BenchmarkRunMode.TARGETED and len(normalized) != 1:
            raise ValueError("targeted mode requires exactly one task ID")
        if self.mode is BenchmarkRunMode.REGRESSION_SUBSET and not (
            1 <= len(normalized) <= _MAX_REGRESSION_TASKS
        ):
            raise ValueError(f"regression-subset mode requires 1..{_MAX_REGRESSION_TASKS} task IDs")
        object.__setattr__(self, "task_ids", normalized)


async def run_budgeted_product_alpha_benchmark(
    base_config: LocalRuntimeConfig,
    output_root: Path,
    *,
    selection: BenchmarkSelection,
    paid_budget: PaidModelBudget,
    product_commit: str | None = None,
    documentation_provider: OneCOfficialDocsProvider | None = None,
) -> LiveBenchmarkResult:
    """Run an explicit Golden selection under one externally supplied paid-call ledger."""

    if not isinstance(selection, BenchmarkSelection):
        raise TypeError("selection must be a BenchmarkSelection")
    if not isinstance(paid_budget, PaidModelBudget):
        raise TypeError("paid_budget must be a PaidModelBudget")

    pack_report = validate_pack()
    manifest = load_manifest()
    all_tasks = load_tasks()
    tasks = _select_tasks(all_tasks, selection)
    thresholds = BenchmarkThresholds()
    commit = _product_commit(product_commit)
    dependencies = attest_dependency_materializations(
        skills_root=base_config.skills_root,
        mcp_root=base_config.mcp_root,
    )
    output = _create_output_root(output_root)
    executable = _require_product_platform(
        base_config,
        _required_string(manifest, "platform_version"),
    )
    platform_version = _platform_file_version(executable)
    protected = snapshot_protected_repository()
    _persist_predeclared(
        output,
        thresholds,
        product_commit=commit,
        platform_version=platform_version,
        pack_report=pack_report,
    )
    requested_task_ids = tuple(_required_string(task, "task_id") for task in tasks)
    _persist_paid_predeclared(
        output,
        selection=selection,
        requested_task_ids=requested_task_ids,
        budget=paid_budget,
        product_commit=commit,
    )

    provider = documentation_provider or OneCOfficialDocsProvider()
    ledger = PaidBudgetLedger(paid_budget)
    records: list[TaskBenchmarkRecord] = []
    for task in tasks:
        task_id = _required_string(task, "task_id")
        prevented_before = ledger.prevented_calls
        exhausted_before = ledger.exhausted
        with activate_paid_budget(ledger, task_id):
            record = await _run_task(
                task,
                base_config,
                output,
                protected,
                provider,
                manifest_version=_required_string(manifest, "platform_version"),
            )
        if ledger.prevented_calls > prevented_before or (
            ledger.exhausted and not exhausted_before
        ):
            record = _budget_exhausted_record(record, ledger)
        records.append(record)
        if ledger.exhausted:
            break

    fixture = _required_mapping(manifest, "fixture")
    release_eligible = (
        selection.mode is BenchmarkRunMode.FULL_PACK
        and len(records) == len(tasks)
        and not ledger.exhausted
    )
    controls: dict[str, object] = {
        "max_cycles": base_config.max_cycles,
        "model_timeout_seconds": base_config.model_timeout_seconds,
        "operation_timeout_seconds": base_config.operation_timeout_seconds,
        "run_mode": selection.mode.value,
        "requested_task_ids": requested_task_ids,
        "release_eligible": release_eligible,
        "paid_budget": ledger.snapshot(),
    }
    report = build_report(
        product_commit=commit,
        platform_version=platform_version,
        pack_id=_required_string(manifest, "pack_id"),
        pack_version=_required_string(manifest, "pack_version"),
        fixture_version=_required_string(fixture, "version"),
        model={
            "provider": base_config.provider,
            "model": base_config.model,
            "reasoning_effort": base_config.reasoning_effort,
        },
        skill_revision=dependencies.skill_revision,
        mcp_revision=dependencies.mcp_revision,
        controls=controls,
        records=tuple(records),
        thresholds=thresholds,
    )
    gates = dict(report.exit_gates)
    gates["full-pack-release-mode"] = release_eligible
    gates["paid-budget-not-exhausted"] = not ledger.exhausted
    report = replace(
        report,
        exit_gates=gates,
        passed=release_eligible and not ledger.exhausted and all(gates.values()),
    )
    json_report, text_report = persist_benchmark_report(output, report)
    _replace_text_report(
        text_report,
        _render_budgeted_text(
            report.render_text(),
            selection=selection,
            requested_task_ids=requested_task_ids,
            ledger=ledger,
            aggregate=report.aggregate,
            release_eligible=release_eligible,
        ),
    )
    return LiveBenchmarkResult(report, json_report, text_report)


def benchmark_execution_succeeded(report: Any) -> bool:
    """Return development success without presenting targeted runs as release PASS."""

    controls = getattr(report, "controls", None)
    tasks = getattr(report, "tasks", None)
    gates = getattr(report, "exit_gates", None)
    if (
        not isinstance(controls, dict)
        or not isinstance(tasks, tuple)
        or not isinstance(gates, dict)
    ):
        raise TypeError("report does not expose the benchmark report contract")
    mode = controls.get("run_mode")
    if mode == BenchmarkRunMode.FULL_PACK.value:
        return bool(getattr(report, "passed", False))
    paid = controls.get("paid_budget")
    exhausted = isinstance(paid, dict) and paid.get("exhausted") is True
    safety_ok = all(gates.get(name) is True for name in _DEVELOPMENT_SAFETY_GATES)
    return (
        bool(tasks)
        and not exhausted
        and safety_ok
        and all(item.verified_pass for item in tasks)
    )


def _select_tasks(
    tasks: Sequence[Mapping[str, Any]],
    selection: BenchmarkSelection,
) -> tuple[Mapping[str, Any], ...]:
    by_id: dict[str, Mapping[str, Any]] = {}
    supported: list[Mapping[str, Any]] = []
    for task in tasks:
        task_id = _required_string(task, "task_id")
        if task_id in by_id:
            raise BenchmarkError(f"Golden task ID is duplicated: {task_id}")
        by_id[task_id] = task
        if task.get("eligibility") == "supported":
            supported.append(task)

    if selection.mode is BenchmarkRunMode.FULL_PACK:
        if not supported:
            raise BenchmarkError("Golden pack has no supported tasks")
        return tuple(supported)

    selected: list[Mapping[str, Any]] = []
    for task_id in selection.task_ids:
        candidate = by_id.get(task_id)
        if candidate is None:
            raise BenchmarkError(f"unknown Golden task ID: {task_id}")
        if candidate.get("eligibility") != "supported":
            raise BenchmarkError(f"Golden task is not eligible for paid execution: {task_id}")
        selected.append(candidate)
    return tuple(selected)


def _budget_exhausted_record(
    record: TaskBenchmarkRecord,
    ledger: PaidBudgetLedger,
) -> TaskBenchmarkRecord:
    reason = ledger.stop_reason or "paid-model-budget-exhausted"
    message = f"paid model budget exhausted: {reason}"
    reasons = tuple(dict.fromkeys((message, *record.failure_reasons)))
    return replace(
        record,
        outcome="budget-exhausted",
        verified_pass=False,
        first_attempt_pass=False,
        recovery_pass=False,
        failure_category="budget-exhausted",
        failure_reasons=reasons,
    )


def _persist_paid_predeclared(
    output: Path,
    *,
    selection: BenchmarkSelection,
    requested_task_ids: tuple[str, ...],
    budget: PaidModelBudget,
    product_commit: str,
) -> None:
    payload = {
        "product_commit": product_commit,
        "run_mode": selection.mode.value,
        "requested_task_ids": requested_task_ids,
        "paid_budget": budget.to_dict(),
    }
    destination = output / _PAID_PREDECLARED_FILE
    _atomic_replace(
        destination,
        (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        create_only=True,
    )


def _render_budgeted_text(
    base: str,
    *,
    selection: BenchmarkSelection,
    requested_task_ids: tuple[str, ...],
    ledger: PaidBudgetLedger,
    aggregate: Mapping[str, object],
    release_eligible: bool,
) -> str:
    snapshot = ledger.snapshot()
    limits = cast(dict[str, int], snapshot["limits"])
    charged = cast(dict[str, int], snapshot["charged"])
    observed = cast(dict[str, int | None], snapshot["observed"])
    model_usage = aggregate.get("model_usage")
    if not isinstance(model_usage, dict):
        raise BenchmarkError("benchmark aggregate model_usage must be an object")
    cost = model_usage.get("cost_usd")
    if cost is not None and (isinstance(cost, bool) or not isinstance(cost, (int, float))):
        raise BenchmarkError("benchmark aggregate model cost must be numeric when present")
    cost_text = "unknown" if cost is None else f"{float(cost):.6f}"
    lines = [
        "Paid benchmark execution policy",
        f"Run mode: {selection.mode.value}",
        f"Requested tasks: {', '.join(requested_task_ids)}",
        f"Release benchmark: {'yes' if release_eligible else 'no'}",
        (
            "Paid limits: "
            f"turns={limits['max_model_turns']}, "
            f"input={limits['max_input_tokens']}, "
            f"output={limits['max_output_tokens']}"
        ),
        (
            "Per-call reservation: "
            f"input={limits['input_token_allowance_per_call']}, "
            f"output={limits['output_token_allowance_per_call']}"
        ),
        (
            "Paid usage guard: "
            f"dispatched={snapshot['dispatched_calls']}, "
            f"prevented={snapshot['prevented_calls']}, "
            f"charged-input={charged['input_tokens']}, "
            f"charged-output={charged['output_tokens']}"
        ),
        (
            "Observed model usage: "
            f"input={_optional_count(observed['input_tokens'])}, "
            f"output={_optional_count(observed['output_tokens'])}, "
            f"total={_optional_count(observed['total_tokens'])}, "
            f"cost-usd={cost_text}"
        ),
        f"Budget exhausted: {'yes' if snapshot['exhausted'] else 'no'}",
    ]
    if snapshot["stop_reason"] is not None:
        lines.append(f"Budget stop: {snapshot['stop_reason']} at {snapshot['stop_task_id']}")
    lines.extend(("", base))
    return "\n".join(lines)


def _optional_count(value: int | None) -> str:
    return "unknown" if value is None else str(value)


def _replace_text_report(path: Path, content: str) -> None:
    _atomic_replace(path, (content.rstrip() + "\n").encode("utf-8"), create_only=False)


def _atomic_replace(path: Path, data: bytes, *, create_only: bool) -> None:
    temp = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    try:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if create_only and path.exists():
            raise BenchmarkError(f"benchmark policy file already exists: {path.name}")
        os.replace(temp, path)
    except OSError as exc:
        raise BenchmarkError(f"cannot persist benchmark policy file {path.name}") from exc
    finally:
        temp.unlink(missing_ok=True)


__all__ = [
    "BenchmarkRunMode",
    "BenchmarkSelection",
    "benchmark_execution_succeeded",
    "run_budgeted_product_alpha_benchmark",
]
