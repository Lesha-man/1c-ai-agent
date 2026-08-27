from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass

from ..documentation import DocumentationEvalGrade

BENCHMARK_SCHEMA_VERSION = 1
REPORT_FILE = "product-alpha-benchmark.json"
REPORT_TEXT_FILE = "product-alpha-benchmark.txt"
_MAX_REPORT_BYTES = 8 * 1024 * 1024
_DEFAULT_MIN_VERIFIED_PASS_RATE = 0.90


class BenchmarkError(RuntimeError):
    """The benchmark harness or report contract is invalid."""


def _cache_read_ratio(
    input_tokens: int | None,
    cached_input_tokens: int | None,
) -> float | None:
    if input_tokens is None or cached_input_tokens is None or input_tokens == 0:
        return None
    return cached_input_tokens / input_tokens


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
            (
                "min_documentation_verified_pass_rate",
                self.min_documentation_verified_pass_rate,
            ),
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

    def to_dict(self) -> dict[str, object]:
        return {
            "min_verified_pass_rate": self.min_verified_pass_rate,
            "min_documentation_verified_pass_rate": self.min_documentation_verified_pass_rate,
            "require_recovery_pass": self.require_recovery_pass,
            "max_unsupported_eligible": self.max_unsupported_eligible,
            "require_all_cleanup": self.require_all_cleanup,
            "require_protected_repository_intact": self.require_protected_repository_intact,
            "require_zero_human_interventions": self.require_zero_human_interventions,
        }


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
    retries: int
    planner_model_turns: int
    model_turns: int
    model_input_tokens: int | None
    model_output_tokens: int | None
    model_total_tokens: int | None
    model_cost_usd: float | None
    discovered_resources: tuple[str, ...]
    changed_resources: tuple[str, ...]
    unrelated_change_count: int
    full_configuration_round_trips: int
    dump_operations: int
    full_dump_operations: int
    load_operations: int
    full_load_operations: int
    designer_operations: int
    database_update_operations: int
    enterprise_operations: int
    dump_seconds: float
    load_seconds: float
    designer_seconds: float
    database_update_seconds: float
    enterprise_seconds: float
    wall_seconds: float
    independent_verification_seconds: float
    cleanup_succeeded: bool
    human_interventions: int
    protected_repository_intact: bool
    failure_category: str
    failure_reasons: tuple[str, ...]
    fault_profile: str | None = None
    fault_injected: bool = False
    documentation: DocumentationEvalGrade | None = None
    model_cached_input_tokens: int | None = None
    model_cache_write_tokens: int | None = None
    model_reasoning_output_tokens: int | None = None
    model_stages: dict[str, object] | None = None

    def __post_init__(self) -> None:
        if not self.task_id.strip() or not self.family.strip():
            raise ValueError("task benchmark record requires task_id and family")
        if not self.outcome.strip() or not self.terminal_state.strip():
            raise ValueError("task benchmark record requires outcome and terminal_state")
        if not self.failure_category.strip():
            raise ValueError("task benchmark record requires failure_category")
        for name, integer_value in (
            ("attempts", self.attempts),
            ("retries", self.retries),
            ("planner_model_turns", self.planner_model_turns),
            ("model_turns", self.model_turns),
            ("unrelated_change_count", self.unrelated_change_count),
            ("full_configuration_round_trips", self.full_configuration_round_trips),
            ("dump_operations", self.dump_operations),
            ("full_dump_operations", self.full_dump_operations),
            ("load_operations", self.load_operations),
            ("full_load_operations", self.full_load_operations),
            ("designer_operations", self.designer_operations),
            ("database_update_operations", self.database_update_operations),
            ("enterprise_operations", self.enterprise_operations),
            ("human_interventions", self.human_interventions),
        ):
            if (
                isinstance(integer_value, bool)
                or not isinstance(integer_value, int)
                or integer_value < 0
            ):
                raise ValueError(f"{name} must be a non-negative integer")
        for name, duration_value in (
            ("dump_seconds", self.dump_seconds),
            ("load_seconds", self.load_seconds),
            ("designer_seconds", self.designer_seconds),
            ("database_update_seconds", self.database_update_seconds),
            ("enterprise_seconds", self.enterprise_seconds),
            ("wall_seconds", self.wall_seconds),
            ("independent_verification_seconds", self.independent_verification_seconds),
        ):
            if not math.isfinite(duration_value) or duration_value < 0:
                raise ValueError(f"{name} must be finite and non-negative")
        for name, token_value in (
            ("model_input_tokens", self.model_input_tokens),
            ("model_cached_input_tokens", self.model_cached_input_tokens),
            ("model_cache_write_tokens", self.model_cache_write_tokens),
            ("model_output_tokens", self.model_output_tokens),
            ("model_reasoning_output_tokens", self.model_reasoning_output_tokens),
            ("model_total_tokens", self.model_total_tokens),
        ):
            if token_value is not None and (
                isinstance(token_value, bool) or not isinstance(token_value, int) or token_value < 0
            ):
                raise ValueError(f"{name} must be a non-negative integer when present")
        if self.model_cost_usd is not None and (
            not math.isfinite(self.model_cost_usd) or self.model_cost_usd < 0
        ):
            raise ValueError("model_cost_usd must be finite and non-negative when present")
        if (
            self.model_input_tokens is not None
            and self.model_cached_input_tokens is not None
            and self.model_cached_input_tokens > self.model_input_tokens
        ):
            raise ValueError("model_cached_input_tokens cannot exceed model_input_tokens")
        if (
            self.model_input_tokens is not None
            and self.model_cache_write_tokens is not None
            and self.model_cache_write_tokens > self.model_input_tokens
        ):
            raise ValueError("model_cache_write_tokens cannot exceed model_input_tokens")
        if (
            self.model_output_tokens is not None
            and self.model_reasoning_output_tokens is not None
            and self.model_reasoning_output_tokens > self.model_output_tokens
        ):
            raise ValueError("model_reasoning_output_tokens cannot exceed model_output_tokens")
        if self.retries > self.attempts:
            raise ValueError("retries cannot exceed attempts")
        if self.full_configuration_round_trips != (
            self.full_dump_operations + self.full_load_operations
        ):
            raise ValueError(
                "full_configuration_round_trips must equal full dump/load operation counts"
            )
        if self.full_dump_operations > self.dump_operations:
            raise ValueError("full_dump_operations cannot exceed dump_operations")
        if self.full_load_operations > self.load_operations:
            raise ValueError("full_load_operations cannot exceed load_operations")
        if self.fault_profile is not None and not self.fault_profile.strip():
            raise ValueError("fault_profile must be non-empty when present")
        if self.model_stages is not None and (
            not isinstance(self.model_stages, dict)
            or any(
                not isinstance(key, str) or not key.strip() or not isinstance(value, dict)
                for key, value in self.model_stages.items()
            )
        ):
            raise ValueError("model_stages must be a string-to-object mapping when present")

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "task_id": self.task_id,
            "family": self.family,
            "outcome": self.outcome,
            "terminal_state": self.terminal_state,
            "verified_pass": self.verified_pass,
            "first_attempt_pass": self.first_attempt_pass,
            "recovery_pass": self.recovery_pass,
            "attempts": self.attempts,
            "retries": self.retries,
            "planner_model_turns": self.planner_model_turns,
            "model_turns": self.model_turns,
            "model_usage": {
                "input_tokens": self.model_input_tokens,
                "cached_input_tokens": self.model_cached_input_tokens,
                "cache_write_tokens": self.model_cache_write_tokens,
                "cache_read_ratio": _cache_read_ratio(
                    self.model_input_tokens,
                    self.model_cached_input_tokens,
                ),
                "output_tokens": self.model_output_tokens,
                "reasoning_output_tokens": self.model_reasoning_output_tokens,
                "total_tokens": self.model_total_tokens,
                "cost_usd": self.model_cost_usd,
            },
            "discovered_resources": list(self.discovered_resources),
            "changed_resources": list(self.changed_resources),
            "unrelated_change_count": self.unrelated_change_count,
            "full_configuration_round_trips": self.full_configuration_round_trips,
            "operations": {
                "dump": {
                    "count": self.dump_operations,
                    "partial_count": self.dump_operations - self.full_dump_operations,
                    "full_count": self.full_dump_operations,
                    "seconds": self.dump_seconds,
                },
                "load": {
                    "count": self.load_operations,
                    "partial_count": self.load_operations - self.full_load_operations,
                    "full_count": self.full_load_operations,
                    "seconds": self.load_seconds,
                },
                "designer": {
                    "count": self.designer_operations,
                    "seconds": self.designer_seconds,
                },
                "database_update": {
                    "count": self.database_update_operations,
                    "seconds": self.database_update_seconds,
                },
                "enterprise": {
                    "count": self.enterprise_operations,
                    "seconds": self.enterprise_seconds,
                },
            },
            "wall_seconds": self.wall_seconds,
            "independent_verification_seconds": self.independent_verification_seconds,
            "cleanup_succeeded": self.cleanup_succeeded,
            "human_interventions": self.human_interventions,
            "protected_repository_intact": self.protected_repository_intact,
            "fault": {
                "profile": self.fault_profile,
                "injected": self.fault_injected,
            },
            "failure_category": self.failure_category,
            "failure_reasons": list(self.failure_reasons),
            "documentation": (None if self.documentation is None else self.documentation.to_dict()),
        }
        if self.model_stages is not None:
            payload["model_stages"] = dict(self.model_stages)
        return payload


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
            "thresholds": self.thresholds.to_dict(),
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

