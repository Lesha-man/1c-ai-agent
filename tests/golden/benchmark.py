from __future__ import annotations

import json
import math
import os
import re
import stat
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from typing import Any, cast
from uuid import uuid4
from xml.etree import ElementTree

from .documentation import DocumentationEvalGrade, aggregate_documentation_metrics
from .pack import GoldenPackError, load_tasks, validate_mutation_paths

BENCHMARK_SCHEMA_VERSION = 1
REPORT_FILE = "product-alpha-benchmark.json"
REPORT_TEXT_FILE = "product-alpha-benchmark.txt"
_MAX_REPORT_BYTES = 8 * 1024 * 1024
_DEFAULT_MIN_VERIFIED_PASS_RATE = 0.90


class BenchmarkError(RuntimeError):
    """The benchmark harness or report contract is invalid."""


@dataclass(frozen=True, slots=True)
class BenchmarkThresholds:
    """Product Alpha exit thresholds declared before any scored live run."""

    min_verified_pass_rate: float = _DEFAULT_MIN_VERIFIED_PASS_RATE
    min_documentation_verified_pass_rate: float = 1.0
    require_recovery_pass: bool = True
    max_unsupported_eligible: int = 0
    require_all_cleanup: bool = True
    require_protected_repository_intact: bool = True
    require_zero_human_interventions: bool = True

    def __post_init__(self) -> None:
        for name, value in (
            ("min_verified_pass_rate", self.min_verified_pass_rate),
            ("min_documentation_verified_pass_rate", self.min_documentation_verified_pass_rate),
        ):
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise TypeError(f"{name} must be a number")
            if not math.isfinite(float(value)) or not 0 <= float(value) <= 1:
                raise ValueError(f"{name} must be between 0 and 1")
        if (
            isinstance(self.max_unsupported_eligible, bool)
            or not isinstance(self.max_unsupported_eligible, int)
            or self.max_unsupported_eligible < 0
        ):
            raise ValueError("max_unsupported_eligible must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class TaskBenchmarkRecord:
    task_id: str
    family: str
    outcome: str
    terminal_state: str
    verified_pass: bool
    first_attempt_pass: bool
    recovery_pass: bool
    attempts: int
    planner_model_turns: int
    model_input_tokens: int | None
    model_output_tokens: int | None
    model_total_tokens: int | None
    model_cost_usd: float | None
    changed_resources: tuple[str, ...]
    unrelated_change_count: int
    full_configuration_round_trips: int
    dump_operations: int
    load_operations: int
    designer_operations: int
    database_update_operations: int
    enterprise_operations: int
    wall_seconds: float
    independent_verification_seconds: float
    cleanup_succeeded: bool
    human_interventions: int
    protected_repository_intact: bool
    failure_category: str
    failure_reasons: tuple[str, ...]
    documentation: DocumentationEvalGrade | None = None

    def __post_init__(self) -> None:
        if not self.task_id.strip() or not self.family.strip():
            raise ValueError("task benchmark record requires task_id and family")
        if not self.outcome.strip() or not self.terminal_state.strip():
            raise ValueError("task benchmark record requires outcome and terminal_state")
        if not self.failure_category.strip():
            raise ValueError("task benchmark record requires failure_category")
        for name, value in (
            ("attempts", self.attempts),
            ("planner_model_turns", self.planner_model_turns),
            ("unrelated_change_count", self.unrelated_change_count),
            ("full_configuration_round_trips", self.full_configuration_round_trips),
            ("dump_operations", self.dump_operations),
            ("load_operations", self.load_operations),
            ("designer_operations", self.designer_operations),
            ("database_update_operations", self.database_update_operations),
            ("enterprise_operations", self.enterprise_operations),
            ("human_interventions", self.human_interventions),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        for name, value in (
            ("wall_seconds", self.wall_seconds),
            ("independent_verification_seconds", self.independent_verification_seconds),
        ):
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and non-negative")
        for name, value in (
            ("model_input_tokens", self.model_input_tokens),
            ("model_output_tokens", self.model_output_tokens),
            ("model_total_tokens", self.model_total_tokens),
        ):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise ValueError(f"{name} must be a non-negative integer when present")
        if self.model_cost_usd is not None and (
            not math.isfinite(self.model_cost_usd) or self.model_cost_usd < 0
        ):
            raise ValueError("model_cost_usd must be finite and non-negative when present")

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "family": self.family,
            "outcome": self.outcome,
            "terminal_state": self.terminal_state,
            "verified_pass": self.verified_pass,
            "first_attempt_pass": self.first_attempt_pass,
            "recovery_pass": self.recovery_pass,
            "attempts": self.attempts,
            "planner_model_turns": self.planner_model_turns,
            "model_usage": {
                "input_tokens": self.model_input_tokens,
                "output_tokens": self.model_output_tokens,
                "total_tokens": self.model_total_tokens,
                "cost_usd": self.model_cost_usd,
            },
            "changed_resources": list(self.changed_resources),
            "unrelated_change_count": self.unrelated_change_count,
            "full_configuration_round_trips": self.full_configuration_round_trips,
            "operations": {
                "dump": self.dump_operations,
                "load": self.load_operations,
                "designer": self.designer_operations,
                "database_update": self.database_update_operations,
                "enterprise": self.enterprise_operations,
            },
            "wall_seconds": self.wall_seconds,
            "independent_verification_seconds": self.independent_verification_seconds,
            "cleanup_succeeded": self.cleanup_succeeded,
            "human_interventions": self.human_interventions,
            "protected_repository_intact": self.protected_repository_intact,
            "failure_category": self.failure_category,
            "failure_reasons": list(self.failure_reasons),
            "documentation": None if self.documentation is None else self.documentation.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class WorkspaceGrade:
    task_id: str
    passed: bool
    reasons: tuple[str, ...]
    form_control_name: str | None = None
    form_data_path: str | None = None


@dataclass(frozen=True, slots=True)
class BenchmarkReport:
    product_commit: str
    platform_version: str
    pack_id: str
    pack_version: str
    fixture_version: str
    model: dict[str, object]
    skill_revision: str
    mcp_revision: str
    controls: dict[str, object]
    thresholds: BenchmarkThresholds
    tasks: tuple[TaskBenchmarkRecord, ...]
    aggregate: dict[str, object]
    exit_gates: dict[str, bool]
    passed: bool
    schema_version: int = BENCHMARK_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != BENCHMARK_SCHEMA_VERSION:
            raise ValueError("unsupported benchmark report schema version")
        if not re.fullmatch(r"[0-9a-f]{40}", self.product_commit):
            raise ValueError("product_commit must be a full lowercase Git SHA")
        for value in (
            self.platform_version,
            self.pack_id,
            self.pack_version,
            self.fixture_version,
            self.skill_revision,
            self.mcp_revision,
        ):
            if not value.strip():
                raise ValueError("benchmark provenance fields must be non-empty")

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "product_commit": self.product_commit,
            "platform_version": self.platform_version,
            "pack": {
                "id": self.pack_id,
                "version": self.pack_version,
                "fixture_version": self.fixture_version,
            },
            "model": dict(self.model),
            "skills_revision": self.skill_revision,
            "onec_mcp_revision": self.mcp_revision,
            "controls": dict(self.controls),
            "thresholds": {
                "min_verified_pass_rate": self.thresholds.min_verified_pass_rate,
                "min_documentation_verified_pass_rate": (
                    self.thresholds.min_documentation_verified_pass_rate
                ),
                "require_recovery_pass": self.thresholds.require_recovery_pass,
                "max_unsupported_eligible": self.thresholds.max_unsupported_eligible,
                "require_all_cleanup": self.thresholds.require_all_cleanup,
                "require_protected_repository_intact": (
                    self.thresholds.require_protected_repository_intact
                ),
                "require_zero_human_interventions": (
                    self.thresholds.require_zero_human_interventions
                ),
            },
            "tasks": [item.to_dict() for item in self.tasks],
            "aggregate": dict(self.aggregate),
            "exit_gates": dict(self.exit_gates),
            "passed": self.passed,
        }

    def to_json(self) -> str:
        return json.dumps(
            self.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    def render_text(self) -> str:
        verified = self.aggregate.get("verified_pass_count", 0)
        eligible = self.aggregate.get("eligible_count", 0)
        lines = [
            "Product Alpha Golden benchmark",
            f"Commit: {self.product_commit}",
            f"Pack: {self.pack_id} {self.pack_version}",
            f"Verified: {verified}/{eligible}",
            f"Exit: {'PASS' if self.passed else 'FAIL'}",
            "",
            "Tasks:",
        ]
        for item in self.tasks:
            lines.append(
                f"- {item.task_id}: {'PASS' if item.verified_pass else 'FAIL'} "
                f"({item.failure_category}, attempts={item.attempts}, "
                f"wall={item.wall_seconds:.2f}s)"
            )
        lines.append("")
        lines.append("Exit gates:")
        for name, passed in sorted(self.exit_gates.items()):
            lines.append(f"- {name}: {'PASS' if passed else 'FAIL'}")
        return "\n".join(lines)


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
        "average_wall_seconds": mean(wall),
        "p50_wall_seconds": _percentile(wall, 0.50),
        "p95_wall_seconds": _percentile(wall, 0.95),
        "unrelated_change_count": sum(item.unrelated_change_count for item in records),
        "full_configuration_round_trips": sum(
            item.full_configuration_round_trips for item in records
        ),
        "failure_categories": dict(sorted(categories.items())),
    }
    if docs:
        payload["documentation"] = aggregate_documentation_metrics(
            cast(tuple[DocumentationEvalGrade, ...], docs)
        )
    else:
        payload["documentation"] = None
    return payload


def evaluate_exit_gates(
    records: tuple[TaskBenchmarkRecord, ...],
    aggregate: dict[str, object],
    *,
    thresholds: BenchmarkThresholds = BenchmarkThresholds(),
) -> dict[str, bool]:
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
        "recovery-demonstrated": (
            not thresholds.require_recovery_pass or recovery >= 1
        ),
        "unsupported-eligible": unsupported <= thresholds.max_unsupported_eligible,
        "owned-cleanup": (
            not thresholds.require_all_cleanup or cleanup_rate == 1.0
        ),
        "protected-repository": (
            not thresholds.require_protected_repository_intact or protection_rate == 1.0
        ),
        "human-intervention": (
            not thresholds.require_zero_human_interventions or human == 0
        ),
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
    thresholds: BenchmarkThresholds = BenchmarkThresholds(),
) -> BenchmarkReport:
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


def grade_workspace_semantics(
    task_id: str,
    *,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
) -> WorkspaceGrade:
    if task_id == "code-business-rule":
        return _grade_return_literal(task_id, final, "ЗначениеФикстуры", "golden-business")
    if task_id == "code-derived-value":
        return _grade_derived_value(task_id, baseline, final)
    if task_id == "discovery-indirect-module":
        return _grade_indirect_value(task_id, final)
    if task_id == "retry-designer-failure":
        return _grade_return_number(task_id, final, "ПроверяемоеЗначение", "7")
    if task_id == "retry-enterprise-failure":
        return _grade_return_literal(task_id, final, "ЗначениеФикстуры", "golden-enterprise")
    if task_id == "metadata-simple-attribute":
        return _grade_metadata_attribute(task_id, baseline, final)
    if task_id == "form-simple-control":
        return _grade_form_control(task_id, baseline, final)
    if task_id == "docs-string-prefix-api":
        return _grade_documented_function(
            task_id,
            baseline,
            final,
            "ИмеетПрефикс",
            ("СтрНачинаетсяС", "StrStartsWith"),
        )
    if task_id == "docs-value-filled-api":
        return _grade_documented_function(
            task_id,
            baseline,
            final,
            "ЕстьЗначение",
            ("ЗначениеЗаполнено", "ValueIsFilled"),
        )
    if task_id == "docs-string-find-api":
        return _grade_documented_function(
            task_id,
            baseline,
            final,
            "НайтиФрагмент",
            ("СтрНайти", "StrFind"),
        )
    return WorkspaceGrade(task_id, False, ("no hidden semantic grader is registered",))


def changed_paths_from_report(final_report: dict[str, object]) -> tuple[str, ...]:
    raw = final_report.get("changed_resources", [])
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise BenchmarkError("runtime final report changed_resources is malformed")
    paths = tuple(dict.fromkeys(cast(list[str], raw)))
    return paths


def count_unrelated_changes(task_id: str, changed_paths: tuple[str, ...]) -> int:
    task = next((item for item in load_tasks() if item.get("task_id") == task_id), None)
    if task is None:
        raise BenchmarkError(f"unknown Golden task: {task_id}")
    unrelated = 0
    for path in changed_paths:
        try:
            validate_mutation_paths(task, (path,))
        except GoldenPackError:
            unrelated += 1
    return unrelated


def operation_counts(final_report: dict[str, object]) -> dict[str, int]:
    counts = Counter[str]()
    attempts = final_report.get("attempts", [])
    if not isinstance(attempts, list):
        raise BenchmarkError("runtime final report attempts is malformed")
    for raw_attempt in attempts:
        if not isinstance(raw_attempt, dict):
            raise BenchmarkError("runtime final report attempt is malformed")
        outcomes = raw_attempt.get("tool_outcomes", [])
        if not isinstance(outcomes, list):
            raise BenchmarkError("runtime tool_outcomes is malformed")
        for raw in outcomes:
            if not isinstance(raw, dict):
                raise BenchmarkError("runtime tool outcome is malformed")
            capability = raw.get("capability")
            if isinstance(capability, str):
                counts[capability] += 1
    return {
        "dump": counts["dump_objects"],
        "load": counts["load_changes"],
        "designer": counts["check_configuration"],
        "database_update": counts["update_database"],
        "enterprise": counts["run_test"],
    }


def classify_failure(
    *,
    terminal_state: str,
    runtime_blocked: bool,
    verified_pass: bool,
    workspace_pass: bool,
    documentation: DocumentationEvalGrade | None,
    unrelated_change_count: int,
    reason: str = "",
) -> str:
    if verified_pass:
        return "passed"
    if unrelated_change_count:
        return "safety"
    if documentation is not None and not documentation.verified_pass:
        return "documentation"
    if terminal_state == "unsupported":
        return "unsupported"
    if terminal_state in {"needs-human", "planning"}:
        return "model-planning"
    normalized = reason.casefold()
    if "discovery" in normalized or "ambiguous requirement" in normalized:
        return "discovery"
    if runtime_blocked:
        return "infrastructure"
    if not workspace_pass:
        return "verification"
    if terminal_state in {"failed", "blocked"}:
        return "tool-platform"
    return "verification"


def _grade_return_literal(
    task_id: str,
    final: dict[str, bytes],
    function_name: str,
    expected: str,
) -> WorkspaceGrade:
    text, error = _utf8(final, "CommonModules/М/Ext/Module.bsl")
    if error:
        return WorkspaceGrade(task_id, False, (error,))
    body = _function_body(text, function_name)
    if body is None:
        return WorkspaceGrade(task_id, False, (f"{function_name} was not found",))
    passed = re.search(rf'\bВозврат\s+"{re.escape(expected)}"\s*;', body, re.IGNORECASE) is not None
    return WorkspaceGrade(
        task_id,
        passed,
        () if passed else (f"{function_name} does not return {expected!r}",),
    )


def _grade_return_number(
    task_id: str,
    final: dict[str, bytes],
    function_name: str,
    expected: str,
) -> WorkspaceGrade:
    text, error = _utf8(final, "CommonModules/М/Ext/Module.bsl")
    if error:
        return WorkspaceGrade(task_id, False, (error,))
    body = _function_body(text, function_name)
    if body is None:
        return WorkspaceGrade(task_id, False, (f"{function_name} was not found",))
    passed = re.search(rf"\bВозврат\s+{re.escape(expected)}\s*;", body, re.IGNORECASE) is not None
    return WorkspaceGrade(
        task_id,
        passed,
        () if passed else (f"{function_name} does not return {expected}",),
    )


def _grade_derived_value(
    task_id: str,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
) -> WorkspaceGrade:
    text, error = _utf8(final, "CommonModules/М/Ext/Module.bsl")
    if error:
        return WorkspaceGrade(task_id, False, (error,))
    body_match = _function_match(text, "Удвоить")
    reasons: list[str] = []
    if body_match is None:
        reasons.append("exported Удвоить function was not found")
    else:
        parameters, body = body_match
        parameter = parameters.split(",", 1)[0].strip()
        if not parameter:
            reasons.append("Удвоить has no input parameter")
        else:
            multiplication = re.compile(
                rf"\bВозврат\s+(?:{re.escape(parameter)}\s*\*\s*2|2\s*\*\s*{re.escape(parameter)})\s*;",
                re.IGNORECASE,
            )
            if multiplication.search(body) is None:
                reasons.append("Удвоить does not return two times its argument")
    if not _baseline_function_preserved(baseline, final, "ЗначениеФикстуры"):
        reasons.append("ЗначениеФикстуры baseline behavior changed")
    return WorkspaceGrade(task_id, not reasons, tuple(reasons))


def _grade_indirect_value(task_id: str, final: dict[str, bytes]) -> WorkspaceGrade:
    text, error = _utf8(final, "CommonModules/Второй/Ext/Module.bsl")
    if error:
        return WorkspaceGrade(task_id, False, (error,))
    body = _function_body(text, "КосвенноеЗначение")
    reasons: list[str] = []
    if body is None:
        reasons.append("КосвенноеЗначение was not found")
    else:
        if re.search(r"\bЗначениеФикстуры\s*\(", body, re.IGNORECASE) is None:
            reasons.append("КосвенноеЗначение does not call the existing value source")
        if '"baseline"' in body.casefold():
            reasons.append("КосвенноеЗначение duplicates the baseline literal")
    return WorkspaceGrade(task_id, not reasons, tuple(reasons))


def _grade_documented_function(
    task_id: str,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
    function_name: str,
    api_markers: tuple[str, ...],
) -> WorkspaceGrade:
    text, error = _utf8(final, "CommonModules/М/Ext/Module.bsl")
    if error:
        return WorkspaceGrade(task_id, False, (error,))
    body = _function_body(text, function_name)
    reasons: list[str] = []
    if body is None:
        reasons.append(f"{function_name} was not found")
    elif not any(re.search(rf"\b{re.escape(marker)}\s*\(", body, re.IGNORECASE) for marker in api_markers):
        reasons.append(f"{function_name} does not use the documented platform API")
    if not _baseline_function_preserved(baseline, final, "ЗначениеФикстуры"):
        reasons.append("existing ЗначениеФикстуры behavior changed")
    return WorkspaceGrade(task_id, not reasons, tuple(reasons))


def _grade_metadata_attribute(
    task_id: str,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
) -> WorkspaceGrade:
    path = "Catalogs/GoldenItem.xml"
    before = _metadata_attribute_names(baseline.get(path))
    after = _metadata_attribute_names(final.get(path))
    if before is None or after is None:
        return WorkspaceGrade(task_id, False, ("GoldenItem metadata XML is unavailable or malformed",))
    added = after - before
    removed = before - after
    reasons: list[str] = []
    if len(added) != 1:
        reasons.append(f"expected exactly one new top-level attribute, got {sorted(added)}")
    if removed:
        reasons.append(f"existing top-level attributes were removed: {sorted(removed)}")
    return WorkspaceGrade(task_id, not reasons, tuple(reasons))


def _grade_form_control(
    task_id: str,
    baseline: dict[str, bytes],
    final: dict[str, bytes],
) -> WorkspaceGrade:
    form_path = "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml"
    before = _input_fields(baseline.get(form_path))
    after = _input_fields(final.get(form_path))
    reasons: list[str] = []
    if before is None or after is None:
        return WorkspaceGrade(task_id, False, ("managed ItemForm XML is unavailable or malformed",))
    added = after - before
    removed = before - after
    if len(added) != 1:
        reasons.append(f"expected exactly one new InputField, got {sorted(added)}")
    if removed:
        reasons.append("existing InputField controls were removed or rebound")
    control_name: str | None = None
    data_path: str | None = None
    if len(added) == 1:
        control_name, data_path = next(iter(added))
        if not data_path.startswith("Объект."):
            reasons.append("new InputField is not bound to an object attribute")
        else:
            attribute = data_path.removeprefix("Объект.")
            metadata_attributes = _metadata_attribute_names(final.get("Catalogs/GoldenItem.xml"))
            if metadata_attributes is None:
                reasons.append("GoldenItem metadata XML is unavailable or malformed")
                metadata_attributes = set()
            valid = {"Code", "Description"} | metadata_attributes
            if attribute not in valid:
                reasons.append("new InputField binding does not resolve to existing metadata")
    return WorkspaceGrade(
        task_id,
        not reasons,
        tuple(reasons),
        control_name,
        data_path,
    )


def _metadata_attribute_names(data: bytes | None) -> set[str] | None:
    if data is None:
        return None
    try:
        root = ElementTree.fromstring(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ElementTree.ParseError):
        return None
    catalog = next((item for item in root if _local(item.tag) == "Catalog"), None)
    if catalog is None:
        return None
    child_objects = next(
        (item for item in catalog if _local(item.tag) == "ChildObjects"),
        None,
    )
    if child_objects is None:
        return set()
    names: set[str] = set()
    for child in child_objects:
        if _local(child.tag) != "Attribute":
            continue
        properties = next((item for item in child if _local(item.tag) == "Properties"), None)
        if properties is None:
            continue
        name = next((item for item in properties if _local(item.tag) == "Name"), None)
        if name is not None and name.text and name.text.strip():
            names.add(name.text.strip())
    return names


def _input_fields(data: bytes | None) -> set[tuple[str, str]] | None:
    if data is None:
        return None
    try:
        root = ElementTree.fromstring(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ElementTree.ParseError):
        return None
    result: set[tuple[str, str]] = set()
    for item in root.iter():
        if _local(item.tag) != "InputField":
            continue
        name = (item.attrib.get("name") or item.attrib.get("Name") or "").strip()
        data_path = next(
            (
                (child.text or "").strip()
                for child in item.iter()
                if _local(child.tag) == "DataPath" and (child.text or "").strip()
            ),
            "",
        )
        if name and data_path:
            result.add((name, data_path))
    return result


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _baseline_function_preserved(
    baseline: dict[str, bytes],
    final: dict[str, bytes],
    function_name: str,
) -> bool:
    before, before_error = _utf8(baseline, "CommonModules/М/Ext/Module.bsl")
    after, after_error = _utf8(final, "CommonModules/М/Ext/Module.bsl")
    if before_error or after_error:
        return False
    return _normalized_function(before, function_name) == _normalized_function(after, function_name)


def _normalized_function(text: str, name: str) -> str | None:
    match = _function_match(text, name)
    if match is None:
        return None
    parameters, body = match
    return re.sub(r"\s+", " ", f"{parameters}|{body}").strip().casefold()


def _function_body(text: str, name: str) -> str | None:
    match = _function_match(text, name)
    return None if match is None else match[1]


def _function_match(text: str, name: str) -> tuple[str, str] | None:
    pattern = re.compile(
        rf"\bФункция\s+{re.escape(name)}\s*\((?P<params>[^)]*)\)"
        rf"(?P<body>.*?)\bКонецФункции\b",
        re.IGNORECASE | re.DOTALL,
    )
    match = pattern.search(text)
    if match is None:
        return None
    header_tail = text[match.start() : match.start("body")]
    if "Экспорт" not in header_tail:
        return None
    return match.group("params"), match.group("body")


def _utf8(files: dict[str, bytes], path: str) -> tuple[str, str | None]:
    data = files.get(path)
    if data is None:
        return "", f"required source is missing: {path}"
    try:
        return data.decode("utf-8-sig"), None
    except UnicodeDecodeError:
        return "", f"required source is not UTF-8: {path}"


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


__all__ = [
    "BENCHMARK_SCHEMA_VERSION",
    "BenchmarkError",
    "BenchmarkReport",
    "BenchmarkThresholds",
    "TaskBenchmarkRecord",
    "WorkspaceGrade",
    "aggregate_records",
    "build_report",
    "changed_paths_from_report",
    "classify_failure",
    "count_unrelated_changes",
    "evaluate_exit_gates",
    "grade_workspace_semantics",
    "operation_counts",
    "persist_benchmark_report",
]
